from collections import defaultdict
from datetime import date
import io
import json
import os
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup
import numpy as np
import pdfplumber
import pypdfium2 as pdfium
import pytesseract
import requests

URL_ADRIANA = (
    "https://stma-alcorcon.centrosfest.net/informacionalasfamilias/"
    "servicioscomplementarios/comedor/menuscomedor/"
)
URL_JOSE_WEB = "https://www.gsdeducacion.com/Colegios/GsdLasRozas"
PLANTILLA_JOSE_PDF = (
    "https://www.gsdeducacion.com/pdf/comedor/MENU_10_GNR_LR_{yy}_{mm}.pdf"
)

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

MESES_INV = {v: k for k, v in MESES_ES.items()}

PALABRAS_EXCLUIR_ENLACE_ADRIANA = (
    "convivencia",
    "normativa",
    "reglamento",
    "matricula",
    "matrícula",
    "beca",
    "comedor_normas",
    "proyecto",
    "calendario_escolar",
)

PALABRAS_EXCLUIR_PLATO_ADRIANA = (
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
            for _, val in tag.attrs.items():
                if isinstance(val, str) and (
                    "drive.google.com" in val or ".pdf" in val.lower()
                ):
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

        if any(excluida in texto_contexto for excluida in PALABRAS_EXCLUIR_ENLACE_ADRIANA):
            continue

        es_drive = "drive.google.com" in href.lower()
        es_pdf_menu = ".pdf" in href.lower() and (
            "menu" in texto_contexto
            or "menú" in texto_contexto
            or "comedor" in texto_contexto
        )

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
        resp = requests.get(PLANTILLA_JOSE_PDF, timeout=15)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        for a in soup.find_all("a", href=True):
            href_abs = urljoin(PLANTILLA_JOSE_PDF, a["href"]).split("#")[0]
            if re.search(
                rf"MENU_10_GNR.*_{re.escape(sufijo)}\.pdf(\?.*)?$",
                href_abs,
                re.IGNORECASE,
            ):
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

            cabeceras_x0 = {}
            for w in words:
                txt_up = w["text"].strip().upper().replace("É", "E")
                if txt_up in {"LUNES", "MARTES", "MIERCOLES", "JUEVES", "VIERNES"}:
                    if txt_up not in cabeceras_x0 or w["x0"] < cabeceras_x0[txt_up]:
                        cabeceras_x0[txt_up] = w["x0"]

            orden_dias = ["LUNES", "MARTES", "MIERCOLES", "JUEVES", "VIERNES"]
            cols_detectadas = [
                (d, cabeceras_x0[d]) for d in orden_dias if d in cabeceras_x0
            ]

            if len(cols_detectadas) >= 2:
                cols_detectadas.sort(key=lambda item: item[1])
                col_x0s = [x for _, x in cols_detectadas]
            else:
                ancho_col = page.width / 5
                col_x0s = [ancho_col * i + 10 for i in range(5)]

            rangos_x = []
            for i, x0_actual in enumerate(col_x0s):
                x_min = max(0.0, x0_actual - 10.0)
                x_max = (col_x0s[i + 1] - 8.0) if i + 1 < len(col_x0s) else page.width
                rangos_x.append((x_min, x_max))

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
                    filas_semana[-1][0] = sum(x["top"] for x in filas_semana[-1][1]) / len(
                        filas_semana[-1][1]
                    )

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

            for s_idx, (top_inicio, dias_grp) in enumerate(filas_semana):
                top_fin = (
                    filas_semana[s_idx + 1][0] - 5
                    if s_idx + 1 < len(filas_semana)
                    else page.height
                )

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


def _limpiar_linea_adriana(linea: str) -> str:
    limpia = re.sub(r"\s+", " ", linea).strip(" •-–—|·~®©$€=.,;:\t")
    if not limpia or re.fullmatch(r"\d{1,2}", limpia):
        return ""

    baja = limpia.lower()
    if any(baja.startswith(p) or p in baja for p in PALABRAS_EXCLUIR_PLATO_ADRIANA):
        return ""

    if re.search(
        r"\b(kcal|h\.?\s*c\.?|lip\.?|hc|grasas|hidratos|prote[íi]nas)\b", baja
    ):
        return ""
    if re.search(r"\d+\s*[,.]\s*\d+\s*(lip|hc|p\.|g\b)", baja):
        return ""

    letras = re.findall(r"[a-záéíóúüñ]", baja)
    if len(letras) < 3:
        return ""

    return limpia


def _detectar_mes_anio_en_texto(texto: str, hoy: date) -> tuple[int, int]:
    texto_bajo = texto.lower()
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


def _agrupar_indices_linea(indices: np.ndarray, min_gap: int = 8) -> list[int]:
    if len(indices) == 0:
        return []
    grupos = []
    actual = [int(indices[0])]
    for idx in indices[1:]:
        idx_int = int(idx)
        if idx_int - actual[-1] <= min_gap:
            actual.append(idx_int)
        else:
            grupos.append(int(round(sum(actual) / len(actual))))
            actual = [idx_int]
    grupos.append(int(round(sum(actual) / len(actual))))
    return grupos


def _detectar_lineas_cuadricula(gray: np.ndarray) -> tuple[list[int], list[int]]:
    """
    Detecta líneas horizontales y verticales de la cuadrícula en una imagen en escala de grises.
    """
    alto, ancho = gray.shape
    oscuras = gray < 185

    # Filas donde al menos el 45% del ancho de la imagen es línea oscura
    frac_hor = oscuras.mean(axis=1)
    ys_raw = np.where(frac_hor >= 0.45)[0]
    lineas_y = _agrupar_indices_linea(ys_raw, min_gap=8)

    # Columnas donde al menos el 35% del alto de la imagen es línea oscura
    frac_ver = oscuras.mean(axis=0)
    xs_raw = np.where(frac_ver >= 0.35)[0]
    lineas_x = _agrupar_indices_linea(xs_raw, min_gap=8)

    # Filtrar líneas muy pegadas al borde externo si sobran
    lineas_y = [y for y in lineas_y if 10 < y < alto - 10]
    lineas_x = [x for x in lineas_x if 10 < x < ancho - 10]
    return lineas_x, lineas_y


def _extraer_dia_y_platos_de_celda(texto_celda: str) -> tuple[int | None, list[str]]:
    """
    Extrae el número de día (1..31) de una celda OCR y devuelve (dia, lista_platos).
    """
    lineas_brutas = [ln.strip() for ln in texto_celda.splitlines() if ln.strip()]
    if not lineas_brutas:
        return None, []

    dia_detectado = None
    platos = []

    # Buscar número de día al inicio o en las primeras líneas de la celda
    for idx, ln in enumerate(lineas_brutas):
        m_inicio = re.match(r"^(\d{1,2})\b(.*)$", ln)
        if m_inicio and dia_detectado is None:
            val = int(m_inicio.group(1))
            if 1 <= val <= 31:
                dia_detectado = val
                resto = m_inicio.group(2).strip()
                if resto:
                    limpia = _limpiar_linea_adriana(resto)
                    if limpia:
                        platos.append(limpia)
                continue

        limpia = _limpiar_linea_adriana(ln)
        if not limpia:
            continue

        if platos and (limpia.startswith("(") or limpia[0].islower()):
            platos[-1] = f"{platos[-1]} {limpia}".strip()
        else:
            platos.append(limpia)

    return dia_detectado, platos


def _extraer_registros_desde_imagen_adriana(
    pil_img,
    hoy: date,
    fechas_vistas: set[str],
) -> list[dict]:
    texto_global = pytesseract.image_to_string(pil_img, lang="spa", config="--psm 6")
    anio_pdf, mes_pdf = _detectar_mes_anio_en_texto(texto_global, hoy)

    gray = np.array(pil_img.convert("L"))
    alto, ancho = gray.shape
    lineas_x, lineas_y = _detectar_lineas_cuadricula(gray)

    # Si no se detectan suficientes líneas de cuadrícula, recurrimos a una división en 5 columnas
    if len(lineas_x) < 3 or len(lineas_y) < 3:
        margen_x = int(ancho * 0.08)
        ancho_util = ancho - 2 * margen_x
        lineas_x = [int(margen_x + i * (ancho_util / 5.0)) for i in range(6)]
        lineas_y = [int(alto * 0.15 + i * ((alto * 0.80) / 5.0)) for i in range(6)]

    registros = []
    margen_celda = 4

    for r in range(len(lineas_y) - 1):
        y1, y2 = lineas_y[r], lineas_y[r + 1]
        if (y2 - y1) < 35:
            continue

        for c in range(len(lineas_x) - 1):
            x1, x2 = lineas_x[c], lineas_x[c + 1]
            if (x2 - x1) < 40:
                continue

            crop_x1 = max(0, x1 + margen_celda)
            crop_y1 = max(0, y1 + margen_celda)
            crop_x2 = min(ancho, x2 - margen_celda)
            crop_y2 = min(alto, y2 - margen_celda)
            if crop_x2 <= crop_x1 or crop_y2 <= crop_y1:
                continue

            celda_img = pil_img.crop((crop_x1, crop_y1, crop_x2, crop_y2))
            texto_celda = pytesseract.image_to_string(
                celda_img, lang="spa", config="--psm 6"
            )
            dia_num, platos = _extraer_dia_y_platos_de_celda(texto_celda)

            if dia_num is None or not platos:
                continue

            try:
                fecha_iso = date(anio_pdf, mes_pdf, dia_num).isoformat()
            except ValueError:
                continue

            if fecha_iso in fechas_vistas:
                continue

            fechas_vistas.add(fecha_iso)
            registros.append({
                "fecha": fecha_iso,
                "colegio": "adriana",
                "menu": platos,
            })

    return registros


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

                if not texto_p:
                    page_ium = pdf_ium[idx]
                    bitmap = page_ium.render(scale=3.0)
                    pil_img = bitmap.to_pil()
                    nuevos = _extraer_registros_desde_imagen_adriana(
                        pil_img, hoy, fechas_vistas
                    )
                    if nuevos:
                        registros.extend(nuevos)
                        break
    except Exception as exc:
        print(f"[AVISO Adriana] Error procesando PDF con celdas OCR: {exc}")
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


def fusionar_menus(
    existentes: list[dict], nuevos_jose: list[dict], nuevos_adriana: list[dict]
) -> list[dict]:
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

    return sorted(
        mapa.values(), key=lambda r: (r.get("fecha", ""), r.get("colegio", ""))
    )


def main() -> None:
    hoy = date.today()
    mes_etiqueta = (
        f"{MESES_ES[hoy.month].capitalize()} {hoy.year} ({hoy.strftime('%y_%m')})"
    )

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

    existentes = cargar_menu_existente("menu.json")
    menus_finales = fusionar_menus(existentes, menu_jose, menu_adriana)

    with open("menu.json", "w", encoding="utf-8") as f:
        json.dump(menus_finales, f, ensure_ascii=False, indent=2)

    hoy_iso = hoy.isoformat()
    platos_hoy_jose = [
        r["menu"]
        for r in menus_finales
        if r.get("fecha") == hoy_iso and r.get("colegio") == "jose"
    ]
    if platos_hoy_jose:
        lineas.append("")
        lineas.append(f"🍽️ Hoy ({hoy_iso}) — Jose:")
        lineas.extend(f"  - {item}" for item in platos_hoy_jose[0])

    platos_hoy_adriana = [
        r["menu"]
        for r in menus_finales
        if r.get("fecha") == hoy_iso and r.get("colegio") == "adriana"
    ]
    if platos_hoy_adriana:
        lineas.append("")
        lineas.append(f"🍽️ Hoy ({hoy_iso}) — Adriana (Basal):")
        lineas.extend(f"  - {item}" for item in platos_hoy_adriana[0])

    mensaje = "\n".join(lineas)
    print(mensaje)
    enviar_telegram(mensaje)


if __name__ == "__main__":
    main()
