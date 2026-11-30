from collections import defaultdict
from datetime import date
import io
import json
import os
import re
from urllib.parse import urljoin
from bs4 import BeautifulSoup
import pypdfium2 as pdfium
import pytesseract
import pdfplumber
import requests

URL_ADRIANA = "https://stma-alcorcon.centrosfest.net/informacionalasfamilias/servicioscomplementarios/comedor/menuscomedor/"
URL_JOSE_WEB = "https://www.gsdeducacion.com/Colegios/GsdLasRozas"
PLANTILLA_JOSE_PDF = "https://www.gsdeducacion.com/pdf/comedor/MENU_10_GNR_LR_{yy}_{mm}.pdf"

MESES_ES = {
    1: "enero",
    2: "febrero",
    3: "marzo",
    4: "abril",
    5: "mayo",
    6: "junio",
    7: "julio",
    8: "agosto",
    9: "septiembre",
    10: "octubre",
    11: "noviembre",
    12: "diciembre",
}

MESES_INV = {
    "enero": 1,
    "febrero": 2,
    "marzo": 3,
    "abril": 4,
    "mayo": 5,
    "junio": 6,
    "julio": 7,
    "agosto": 8,
    "septiembre": 9,
    "octubre": 10,
    "noviembre": 11,
    "diciembre": 12,
}

DIAS_SEMANA = ["LUNES", "MARTES", "MIÉRCOLES", "JUEVES", "VIERNES"]

LINEAS_IGNORAR_ADRIANA = (
    "basal",
    "no gluten",
    "sin gluten",
    "vegetariano",
    "alergeno",
    "alérgeno",
    "kris",
    "kcal",
    "ausolan",
    "menuo",
    "festivo",
    "desayuno",
    "desayunos",
    "aula matinal",
    "turno infantil",
)

PALABRAS_EXCLUIR_ADRIANA = (
    "convivencia",
    "normativa",
    "reglamento",
    "matricula",
    "matrícula",
    "beca",
    "comedor_normas",
    "proyecto",
    "calendario_escolar",
    "basal",
    "no gluten",
    "sin gluten",
    "vegetariano",
    "alergeno",
    "alérgeno",
    "ausolan",
    "menuo",
    "festivo",
    "desayuno",
    "desayunos",
    "aula matinal",
    "turno infantil",
    "kcal",
    "h.c.",
    "lip.",
    "panintegral",
    "pan integral",
)


def _limpiar_linea_adriana(linea: str) -> str:
    limpia = re.sub(r"\s+", " ", linea).strip(" •-–—|·~®©\t")
    if not limpia or re.fullmatch(r"\d{1,2}", limpia):
        return ""
    baja = limpia.lower()
    if any(baja.startswith(p) or p in baja for p in PALABRAS_EXCLUIR_ADRIANA):
        return ""
    if len(limpia) < 3:
        return ""
    return limpia

def _detectar_mes_anio_en_palabras(words: list[dict], hoy: date) -> tuple[int, int]:
    texto_bajo = " ".join(w["text"].lower() for w in words)
    mes_detectado = hoy.month
    for nombre_mes, num_mes in MESES_INV.items():
        if nombre_mes in texto_bajo:
            mes_detectado = num_mes
            break

    anio_detectado = hoy.year
    match_anio = re.search(r"\b(202\d)\b", texto_bajo)
    if match_anio:
        anio_detectado = int(match_anio.group(1))
    elif mes_detectado < hoy.month and hoy.month == 12:
        anio_detectado = hoy.year + 1

    return anio_detectado, mes_detectado


def _extraer_registros_de_palabras_adriana(
    words: list[dict],
    ancho_pagina: float,
    alto_pagina: float,
    hoy: date,
    fechas_vistas: set[str],
) -> list[dict]:
    if not words:
        return []

    anio_pdf, mes_pdf = _detectar_mes_anio_en_palabras(words, hoy)

    # 1. Localizar números de día (1..31)
    candidatos_dia = []
    for w in words:
        txt = re.sub(r"[^\d]", "", w["text"].strip())
        if re.fullmatch(r"\d{1,2}", txt):
            val = int(txt)
            if 1 <= val <= 31 and w["top"] > alto_pagina * 0.02:
                candidatos_dia.append({
                    "dia": val,
                    "x0": float(w["x0"]),
                    "top": float(w["top"]),
                })

    if not candidatos_dia:
        return []

    rangos_columnas = _calcular_rangos_columnas(candidatos_dia, ancho_pagina)
    centros_col = [(r[0] + r[1]) / 2.0 for r in rangos_columnas]

    # 2. Agrupar números de día en filas de semana
    candidatos_dia.sort(key=lambda d: (d["top"], d["x0"]))
    filas_dias = []
    for item in candidatos_dia:
        if not filas_dias or abs(item["top"] - filas_dias[-1][0]) > 28.0:
            filas_dias.append([item["top"], [item]])
        else:
            filas_dias[-1][1].append(item)
            filas_dias[-1][0] = sum(x["top"] for x in filas_dias[-1][1]) / len(
                filas_dias[-1][1]
            )

    filas_validas = []
    for top_fila, items in filas_dias:
        # Asignar cada día a su columna más cercana y evitar duplicados en la misma columna
        por_col = {}
        for it in sorted(items, key=lambda x: x["x0"]):
            col_idx = min(range(len(centros_col)), key=lambda c: abs(centros_col[c] - it["x0"]))
            if col_idx not in por_col:
                por_col[col_idx] = it["dia"]
        if len(por_col) >= 1:
            filas_validas.append((top_fila, por_col))

    if not filas_validas:
        return []

    # 3. Agrupar palabras en líneas visuales estrechas (evita mezclar líneas distintas)
    lineas_visuales = []
    for w in sorted(words, key=lambda x: (x["top"], x["x0"])):
        placed = False
        for grupo in lineas_visuales:
            if abs(grupo[0]["top"] - w["top"]) <= 6.0:
                grupo.append(w)
                placed = True
                break
        if not placed:
            lineas_visuales.append([w])

    # 4. Extraer platos por semana y columna usando los rangos fijos de columna
    registros = []
    for idx_f, (top_dias, dia_por_col) in enumerate(filas_validas):
        top_limite = (
            filas_validas[idx_f + 1][0] - 6.0
            if idx_f + 1 < len(filas_validas)
            else alto_pagina * 0.95
        )

        platos_por_col = defaultdict(list)
        for grupo in lineas_visuales:
            y_mid = sum(w["top"] for w in grupo) / len(grupo)
            if not (top_dias + 3.0 < y_mid < top_limite):
                continue

            for col_idx, (x_min, x_max) in enumerate(rangos_columnas):
                if col_idx not in dia_por_col:
                    continue

                palabras_celda = [
                    w["text"].strip()
                    for w in sorted(grupo, key=lambda x: x["x0"])
                    if x_min <= (w["x0"] + w.get("width", 0.0) * 0.25) < x_max
                ]
                if not palabras_celda:
                    continue

                linea_limpia = _limpiar_linea_adriana(" ".join(palabras_celda))
                if not linea_limpia:
                    continue

                lista = platos_por_col[col_idx]
                if lista and linea_limpia.startswith("("):
                    lista[-1] = f"{lista[-1]} {linea_limpia}".strip()
                else:
                    lista.append(linea_limpia)

        for col_idx, dia_num in dia_por_col.items():
            try:
                fecha_iso = date(anio_pdf, mes_pdf, dia_num).isoformat()
            except ValueError:
                continue

            if fecha_iso in fechas_vistas:
                continue

            platos = platos_por_col.get(col_idx, [])
            if not platos:
                continue

            fechas_vistas.add(fecha_iso)
            registros.append({
                "fecha": fecha_iso,
                "colegio": "adriana",
                "menu": platos,
            })

    return registros

def enviar_telegram(texto: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("Faltan TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID en variables de entorno.")
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    resp = requests.post(url, json={"chat_id": chat_id, "text": texto}, timeout=15)
    if not resp.ok:
        print("Detalle Telegram:", resp.status_code, resp.text)
    resp.raise_for_status()


def buscar_menu_adriana(hoy: date) -> list[str]:
    mes_nombre = MESES_ES[hoy.month]
    resp = requests.get(URL_ADRIANA, timeout=15)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    candidatos_mes = []
    candidatos_drive = []

    nodos_url = []
    for tag in soup.find_all(["a", "iframe"]):
        url = (tag.get("href") or tag.get("src") or "").strip()
        if not url and tag.name == "a":
            for attr, val in tag.attrs.items():
                if isinstance(val, str) and ("drive.google.com" in val or ".pdf" in val.lower()):
                    url = val.strip()
                    break
        if url and not url.startswith("#"):
            nodos_url.append((tag, url))

    for tag, href in nodos_url:
        prev_heading = tag.find_previous(["h1", "h2", "h3", "h4"])
        contenedor = tag.find_parent(["article", "section", "div", "li", "p", "td"])
        texto_contexto = " ".join([
            tag.get_text(" ", strip=True),
            prev_heading.get_text(" ", strip=True) if prev_heading else "",
            contenedor.get_text(" ", strip=True) if contenedor else "",
            href,
        ]).lower()

        if any(excluida in texto_contexto for excluida in PALABRAS_EXCLUIR_ADRIANA):
            continue

        es_drive = "drive.google.com" in href.lower()
        es_pdf_menu = ".pdf" in href.lower() and ("menu" in texto_contexto or "menú" in texto_contexto or "comedor" in texto_contexto)

        if not (es_drive or es_pdf_menu):
            continue

        match = re.search(r"drive\.google\.com/file/d/([a-zA-Z0-9_-]+)", href)
        url_final = (
            f"https://drive.google.com/uc?export=download&id={match.group(1)}"
            if match
            else urljoin(URL_ADRIANA, href).split("#")[0]
        )

        if url_final.rstrip("/") == URL_ADRIANA.rstrip("/"):
            continue

        candidatos_drive.append(url_final)
        if mes_nombre in texto_contexto:
            candidatos_mes.append(url_final)

    resultado = candidatos_mes or candidatos_drive
    return list(dict.fromkeys(resultado))


def buscar_menu_jose(hoy: date) -> list[str]:
    sufijo = hoy.strftime("%y_%m")
    encontrados = []

    try:
        resp = requests.get(URL_JOSE_WEB, timeout=15)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        for a in soup.find_all("a", href=True):
            href_abs = urljoin(URL_JOSE_WEB, a["href"]).split("#")[0]
            if re.search(rf"MENU_10_GNR.*_{re.escape(sufijo)}\.pdf(\?.*)?$", href_abs, re.IGNORECASE):
                encontrados.append(href_abs)
    except requests.RequestException:
        pass

    if not encontrados:
        yy, mm = sufijo.split("_")
        url_directa = PLANTILLA_JOSE_PDF.format(yy=yy, mm=mm)
        try:
            r = requests.head(url_directa, timeout=10, allow_redirects=True)
            if r.status_code == 200:
                encontrados.append(url_directa)
        except requests.RequestException:
            pass

    return list(dict.fromkeys(encontrados))


def parsear_menu_jose_grid(url_pdf: str, hoy: date) -> list[dict]:
    resp = requests.get(url_pdf, timeout=20)
    resp.raise_for_status()

    registros = []
    fechas_vistas = set()

    with pdfplumber.open(io.BytesIO(resp.content)) as pdf:
        for page in pdf.pages:
            words = page.extract_words(keep_blank_chars=False)
            if not words:
                continue

            # 1. Localizamos el x0 real de cada cabecera de día (LUNES..VIERNES)
            cabeceras_x0 = {}
            for w in words:
                txt_up = w["text"].strip().upper().replace("É", "E")
                if txt_up in {"LUNES", "MARTES", "MIERCOLES", "JUEVES", "VIERNES"}:
                    if txt_up not in cabeceras_x0 or w["x0"] < cabeceras_x0[txt_up]:
                        cabeceras_x0[txt_up] = w["x0"]

            orden_dias = ["LUNES", "MARTES", "MIERCOLES", "JUEVES", "VIERNES"]
            cols_detectadas = [(d, cabeceras_x0[d]) for d in orden_dias if d in cabeceras_x0]

            if len(cols_detectadas) >= 2:
                cols_detectadas.sort(key=lambda item: item[1])
                col_x0s = [x for _, x in cols_detectadas]
            else:
                ancho_col = page.width / 5
                col_x0s = [ancho_col * i + 10 for i in range(5)]

            # Márgenes estrictos: empieza cerca de x0 de su columna y termina antes del x0 de la siguiente
            rangos_x = []
            for i, x0_actual in enumerate(col_x0s):
                x_min = max(0.0, x0_actual - 10.0)
                if i + 1 < len(col_x0s):
                    x_max = col_x0s[i + 1] - 8.0
                else:
                    x_max = page.width
                rangos_x.append((x_min, x_max))

            # 2. Detectamos números de día (1..31) en la página
            candidatos_dia = []
            for w in words:
                txt = w["text"].strip()
                if re.fullmatch(r"\d{1,2}", txt):
                    val = int(txt)
                    if 1 <= val <= 31 and w["top"] > 60:
                        candidatos_dia.append({
                            "dia": val,
                            "x0": w["x0"],
                            "top": w["top"],
                        })

            if not candidatos_dia:
                continue

            candidatos_dia.sort(key=lambda d: (d["top"], d["x0"]))
            filas_semana = []
            for item in candidatos_dia:
                if not filas_semana or abs(item["top"] - filas_semana[-1][0]) > 15:
                    filas_semana.append([item["top"], [item]])
                else:
                    filas_semana[-1][1].append(item)
                    filas_semana[-1][0] = sum(x["top"] for x in filas_semana[-1][1]) / len(filas_semana[-1][1])

            # 3. Agrupamos palabras en líneas visuales
            lineas_visuales = []
            for w in sorted(words, key=lambda x: (round(x["top"] / 5), x["x0"])):
                placed = False
                for grupo in lineas_visuales:
                    if abs(grupo[0]["top"] - w["top"]) <= 5:
                        grupo.append(w)
                        placed = True
                        break
                if not placed:
                    lineas_visuales.append([w])

            # 4. Extraemos platos dentro de cada celda (franja vertical de semana + rango X de columna)
            for s_idx, (top_inicio, dias_grp) in enumerate(filas_semana):
                top_fin = filas_semana[s_idx + 1][0] - 5 if s_idx + 1 < len(filas_semana) else page.height

                dia_por_col = {}
                for d in dias_grp:
                    mejor_col = min(
                        range(len(col_x0s)),
                        key=lambda c: abs(col_x0s[c] - d["x0"]),
                    )
                    if mejor_col not in dia_por_col:
                        dia_por_col[mejor_col] = d["dia"]

                platos_col = defaultdict(list)
                for grupo in lineas_visuales:
                    y_mid = sum(w["top"] for w in grupo) / len(grupo)
                    if not (top_inicio + 3 < y_mid < top_fin):
                        continue

                    for c_idx, (x_min, x_max) in enumerate(rangos_x):
                        if c_idx not in dia_por_col:
                            continue
                        # Solo tomamos palabras cuyo inicio x0 caiga dentro del rango de esta columna
                        palabras_celda = [
                            w["text"].strip()
                            for w in sorted(grupo, key=lambda x: x["x0"])
                            if x_min <= w["x0"] < x_max
                            and w["text"].strip().upper().replace("É", "E")
                            not in {"LUNES", "MARTES", "MIERCOLES", "JUEVES", "VIERNES"}
                        ]
                        linea_limpia = " ".join(palabras_celda).strip()
                        if not linea_limpia or re.fullmatch(r"\d{1,2}", linea_limpia):
                            continue

                        actual = platos_col[c_idx]
                        # Une continuaciones de plato (p. ej. "(Horneado)" o "rehogado)")
                        if actual and (
                            linea_limpia.startswith("(")
                            or (linea_limpia[0].islower() and not actual[-1].endswith(")"))
                        ):
                            actual[-1] = f"{actual[-1]} {linea_limpia}".strip()
                        else:
                            actual.append(linea_limpia)

                for c_idx, dia_num in dia_por_col.items():
                    try:
                        fecha_iso = date(hoy.year, hoy.month, dia_num).isoformat()
                    except ValueError:
                        continue
                    if fecha_iso in fechas_vistas:
                        continue
                    fechas_vistas.add(fecha_iso)
                    registros.append({
                        "fecha": fecha_iso,
                        "colegio": "jose",
                        "menu": platos_col.get(c_idx, []),
                    })

    return registros


def _limpiar_linea_plato_adriana(linea: str) -> str:
    limpia = re.sub(r"\s+", " ", linea).strip(" •-–—\t")
    if not limpia or re.fullmatch(r"\d{1,2}", limpia):
        return ""
    baja = limpia.lower()
    if any(baja.startswith(pref) or pref in baja for pref in LINEAS_IGNORAR_ADRIANA):
        return ""
    return limpia

def _palabras_desde_ocr(pil_image) -> list[dict]:
    df_data = pytesseract.image_to_data(
        pil_image,
        lang="spa",
        config="--psm 6",
        output_type=pytesseract.Output.DICT,
    )
    palabras = []
    n = len(df_data["text"])
    for i in range(n):
        txt = (df_data["text"][i] or "").strip()
        if not txt:
            continue
        try:
            conf = float(df_data["conf"][i])
        except (ValueError, TypeError):
            conf = 0.0
        if conf < 0:
            continue
        palabras.append({
            "text": txt,
            "x0": float(df_data["left"][i]),
            "top": float(df_data["top"][i]),
            "width": float(df_data["width"][i]),
            "height": float(df_data["height"][i]),
        })
    return palabras

def _calcular_rangos_columnas(dias_detectados: list[dict], ancho_pagina: float) -> list[tuple[float, float]]:
    """
    Agrupa los x0 de los números de día en hasta 5 columnas (L-V) y devuelve
    los rangos (x_min, x_max) de cada columna.
    """
    if not dias_detectados:
        ancho_col = ancho_pagina / 5.0
        return [(i * ancho_col, (i + 1) * ancho_col) for i in range(5)]

    ordenados_x = sorted(d["x0"] for d in dias_detectados)
    clusters = []
    for x in ordenados_x:
        if not clusters or abs(x - clusters[-1]["centro"]) > 45.0:
            clusters.append({"centro": x, "xs": [x]})
        else:
            clusters[-1]["xs"].append(x)
            clusters[-1]["centro"] = sum(clusters[-1]["xs"]) / len(clusters[-1]["xs"])

    centros = [c["centro"] for c in clusters[:5]]
    if len(centros) < 5:
        # Completa si falta alguna columna extrema
        ancho_est = (centros[-1] - centros[0]) / max(1, len(centros) - 1) if len(centros) > 1 else ancho_pagina / 5.0
        while len(centros) < 5:
            centros.append(centros[-1] + ancho_est)

    rangos = []
    for i, cx in enumerate(centros):
        x_min = 0.0 if i == 0 else (centros[i - 1] + cx) / 2.0
        x_max = ancho_pagina if i == len(centros) - 1 else (cx + centros[i + 1]) / 2.0
        rangos.append((x_min, x_max))
    return rangos

def parsear_menu_adriana_grid(url_pdf: str, hoy: date) -> list[dict]:
    try:
        resp = requests.get(url_pdf, timeout=30, allow_redirects=True)
        resp.raise_for_status()
    except requests.RequestException as exc:
        print(f"[AVISO Adriana] Error descargando PDF: {exc}")
        return []

    if not resp.content.startswith(b"%PDF"):
        print("[AVISO Adriana] La respuesta de Drive no empieza por %PDF.")
        return []

    registros = []
    fechas_vistas = set()

    try:
        pdf_ium = pdfium.PdfDocument(io.BytesIO(resp.content))
        with pdfplumber.open(io.BytesIO(resp.content)) as pdf_plumb:
            for idx, page_plumb in enumerate(pdf_plumb.pages):
                texto_p = (page_plumb.extract_text() or "").strip()
                if "desayunos" in texto_p.lower():
                    continue

                if texto_p:
                    words = page_plumb.extract_words(keep_blank_chars=False)
                    ancho = float(page_plumb.width)
                    alto = float(page_plumb.height)
                else:
                    # Página de imagen (ej. páginas 1-4): renderizamos con pypdfium2 y leemos con OCR
                    page_ium = pdf_ium[idx]
                    bitmap = page_ium.render(scale=2.5)
                    pil_img = bitmap.to_pil()
                    ancho = float(pil_img.width)
                    alto = float(pil_img.height)
                    words = _palabras_desde_ocr(pil_img)
                    muestra_ocr = " ".join(w["text"] for w in words[:40])
                    print(
                        f"[OCR Pág {idx + 1}] words={len(words)}, "
                        f"inicio={muestra_ocr!r}"
                    )

                nuevos = _extraer_registros_de_palabras_adriana(
                    words, ancho, alto, hoy, fechas_vistas
                )
                if nuevos:
                    registros.extend(nuevos)
                    # Normalmente el menú Basal completo ocupa una página principal
                    
    except Exception as exc:
        print(f"[AVISO Adriana] Error procesando PDF con OCR/cuadrícula: {exc}")
        return []

    return registros


def cargar_menu_existente(ruta: str = "menu.json") -> list[dict]:
    if not os.path.exists(ruta):
        return []
    try:
        with open(ruta, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception as exc:
        print(f"[AVISO] No se pudo leer {ruta} existente: {exc}")
        return []


def fusionar_menus(existentes: list[dict], nuevos_jose: list[dict], nuevos_adriana: list[dict]) -> list[dict]:
    """
    Conserva registros existentes de otros meses/colegios y reemplaza solo las claves (fecha, colegio)
    que vengan actualizadas en esta ejecución.
    """
    mapa = {}
    for item in existentes:
        fecha = item.get("fecha")
        colegio = item.get("colegio")
        if fecha and colegio:
            mapa[(fecha, colegio)] = item

    for item in nuevos_jose:
        mapa[(item["fecha"], "jose")] = {
            "fecha": item["fecha"],
            "colegio": "jose",
            "menu": item.get("menu", []),
        }

    for item in nuevos_adriana:
        mapa[(item["fecha"], "adriana")] = {
            "fecha": item["fecha"],
            "colegio": "adriana",
            "menu": item.get("menu", []),
        }

    return sorted(mapa.values(), key=lambda r: (r.get("fecha", ""), r.get("colegio", "")))


def main() -> None:
    hoy = date.today()
    mes_etiqueta = f"{MESES_ES[hoy.month].capitalize()} {hoy.year} ({hoy.strftime('%y_%m')})"

    enlaces_adriana = buscar_menu_adriana(hoy)
    enlaces_jose = buscar_menu_jose(hoy)

    lineas = [f"📅 Revisión menús — {mes_etiqueta}", ""]

    lineas.append("👧 Adriana:")
    if enlaces_adriana:
        lineas.extend(f"• {u}" for u in enlaces_adriana)
    else:
        lineas.append("• No se ha encontrado enlace del mes en curso.")

    lineas.append("")
    lineas.append("🏫 Jose (MENU_10_GNR):")
    if enlaces_jose:
        lineas.extend(f"• {u}" for u in enlaces_jose)
    else:
        lineas.append("• No se ha encontrado PDF MENU_10_GNR del mes en curso.")

    menu_jose = []
    if enlaces_jose:
        menu_jose = parsear_menu_jose_grid(enlaces_jose[0], hoy)
        print(f"Días parseados Jose: {len(menu_jose)}")

    menu_adriana = []
    if enlaces_adriana:
        menu_adriana = parsear_menu_adriana_grid(enlaces_adriana[0], hoy)
        print(f"Días parseados Adriana: {len(menu_adriana)}")
        if menu_adriana:
            print("Muestra Adriana:", menu_adriana[0])

    existentes = cargar_menu_existente("menu.json")
    menus_finales = fusionar_menus(existentes, menu_jose, menu_adriana)

    with open("menu.json", "w", encoding="utf-8") as f:
        json.dump(menus_finales, f, ensure_ascii=False, indent=2)

    hoy_iso = hoy.isoformat()
    platos_hoy_jose = [r["menu"] for r in menus_finales if r.get("fecha") == hoy_iso and r.get("colegio") == "jose"]
    if platos_hoy_jose:
        lineas.append("")
        lineas.append(f"🍽️ Hoy ({hoy_iso}) — Jose:")
        lineas.extend(f"  - {item}" for item in platos_hoy_jose[0])

    platos_hoy_adriana = [r["menu"] for r in menus_finales if r.get("fecha") == hoy_iso and r.get("colegio") == "adriana"]
    if platos_hoy_adriana:
        lineas.append("")
        lineas.append(f"🍽️ Hoy ({hoy_iso}) — Adriana (Basal):")
        lineas.extend(f"  - {item}" for item in platos_hoy_adriana[0])

    mensaje = "\n".join(lineas)
    print(mensaje)
    enviar_telegram(mensaje)


if __name__ == "__main__":
    main()
