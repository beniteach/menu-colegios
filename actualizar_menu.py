from collections import defaultdict
from datetime import date
import io
import json
import os
import re
from urllib.parse import urljoin
from bs4 import BeautifulSoup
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

DIAS_SEMANA = ["LUNES", "MARTES", "MIÉRCOLES", "JUEVES", "VIERNES"]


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
    anio_str = str(hoy.year)
    resp = requests.get(URL_ADRIANA, timeout=15)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    enlaces = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith("#"):
            continue

        texto_contexto = " ".join([
            a.get_text(" ", strip=True),
            a.parent.get_text(" ", strip=True) if a.parent else "",
            href,
        ]).lower()

        if mes_nombre in texto_contexto and (anio_str in texto_contexto or hoy.strftime("%y_%m") in texto_contexto):
            match = re.search(r"drive\.google\.com/file/d/([a-zA-Z0-9_-]+)", href)
            if match:
                file_id = match.group(1)
                enlaces.append(f"https://drive.google.com/uc?export=download&id={file_id}")
            else:
                url_limpia = urljoin(URL_ADRIANA, href).split("#")[0]
                if url_limpia.rstrip("/") != URL_ADRIANA.rstrip("/"):
                    enlaces.append(url_limpia)

    return list(dict.fromkeys(enlaces))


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

    with pdfplumber.open(io.BytesIO(resp.content)) as pdf:
        for page in pdf.pages:
            words = page.extract_words(keep_blank_chars=False)
            if not words:
                continue

            # 1. Localizamos las columnas L-V a partir de las palabras LUNES..VIERNES
            pos_dias_semana = []
            for w in words:
                txt_up = w["text"].strip().upper().replace("É", "E")
                if txt_up in {"LUNES", "MARTES", "MIERCOLES", "JUEVES", "VIERNES"}:
                    pos_dias_semana.append((w["x0"] + w["x1"]) / 2)

            if len(pos_dias_semana) >= 2:
                pos_dias_semana.sort()
                centros_col = []
                for x in pos_dias_semana:
                    if not centros_col or abs(x - centros_col[-1][-1]) > 40:
                        centros_col.append([x])
                    else:
                        centros_col[-1].append(x)
                col_x = [sum(g) / len(g) for g in centros_col[:5]]
            else:
                # Respaldo: 5 columnas iguales repartidas en el ancho de la página
                ancho_col = page.width / 5
                col_x = [ancho_col * (i + 0.5) for i in range(5)]

            rangos_x = []
            for i, cx in enumerate(col_x):
                x_min = 0 if i == 0 else (col_x[i - 1] + cx) / 2
                x_max = page.width if i + 1 == len(col_x) else (cx + col_x[i + 1]) / 2
                rangos_x.append((x_min, x_max))

            # 2. Detectamos números de día (1..31) y los agrupamos por fila de semana
            candidatos_dia = []
            for w in words:
                txt = w["text"].strip()
                if re.fullmatch(r"\d{1,2}", txt):
                    val = int(txt)
                    # Filtramos años (2026) o números fuera de día del mes
                    if 1 <= val <= 31 and w["top"] > 60:
                        candidatos_dia.append({
                            "dia": val,
                            "x": (w["x0"] + w["x1"]) / 2,
                            "top": w["top"],
                        })

            if not candidatos_dia:
                continue

            candidatos_dia.sort(key=lambda d: (d["top"], d["x"]))
            grupos_semana = []
            for item in candidatos_dia:
                if not grupos_semana or abs(item["top"] - grupos_semana[-1][0]["top"]) > 15:
                    grupos_semana.append([item])
                else:
                    grupos_semana[-1].append(item)

            # Nos quedamos con filas que parezcan cabeceras de semana (al menos 1 día y no un número aislado de plato)
            filas_semana = []
            for g in grupos_semana:
                # Evitamos tomar la línea "2 3 4 5 6" si aparece como texto corrido sin barra de semana,
                # comprobando que no haya demasiados elementos sueltos o que esté en el rango superior de cada semana
                top_prom = sum(d["top"] for d in g) / len(g)
                filas_semana.append((top_prom, g))

            # 3. Agrupamos todas las palabras en líneas visuales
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

            # 4. Extraemos platos por columna en cada franja de semana
            for s_idx, (top_inicio, dias_grp) in enumerate(filas_semana):
                top_fin = filas_semana[s_idx + 1][0] - 5 if s_idx + 1 < len(filas_semana) else page.height

                dia_por_col = {}
                for d in dias_grp:
                    mejor_col = min(range(len(col_x)), key=lambda c: abs(col_x[c] - d["x"]))
                    # Si ya hay un día asignado en esa columna dentro de la misma banda, conservamos el primero
                    if mejor_col not in dia_por_col:
                        dia_por_col[mejor_col] = d["dia"]

                platos_col = defaultdict(list)
                for grupo in lineas_visuales:
                    y_mid = sum(w["top"] for w in grupo) / len(grupo)
                    if not (top_inicio + 3 < y_mid < top_fin):
                        continue

                    por_c = defaultdict(list)
                    for w in sorted(grupo, key=lambda x: x["x0"]):
                        txt = w["text"].strip()
                        txt_up = txt.upper().replace("É", "E")
                        if txt_up in {"LUNES", "MARTES", "MIERCOLES", "JUEVES", "VIERNES"}:
                            continue
                        cx = (w["x0"] + w["x1"]) / 2
                        for c_idx, (x_min, x_max) in enumerate(rangos_x):
                            if x_min <= cx < x_max:
                                por_c[c_idx].append(txt)
                                break

                    for c_idx, partes in por_c.items():
                        if c_idx in dia_por_col:
                            linea_limpia = " ".join(partes).strip()
                            if linea_limpia and not re.fullmatch(r"\d{1,2}", linea_limpia):
                                actual = platos_col[c_idx]
                                # Si la línea actual empieza con paréntesis o en minúscula y ya hay un plato previo,
                                # la unimos al plato anterior (p. ej. "(Horneado)" o "rehogado)")
                                if actual and (
                                    linea_limpia.startswith("(")
                                    or linea_limpia[0].islower()
                                ):
                                    actual[-1] = f"{actual[-1]} {linea_limpia}".strip()
                                else:
                                    actual.append(linea_limpia)

                for c_idx, dia_num in dia_por_col.items():
                    try:
                        fecha_iso = date(hoy.year, hoy.month, dia_num).isoformat()
                    except ValueError:
                        continue
                    registros.append({
                        "fecha": fecha_iso,
                        "colegio": "jose",
                        "menu": platos_col.get(c_idx, []),
                    }) 

    return registros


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

    with open("menu.json", "w", encoding="utf-8") as f:
        json.dump(menu_jose, f, ensure_ascii=False, indent=2)

    hoy_iso = hoy.isoformat()
    platos_hoy = [r["menu"] for r in menu_jose if r["fecha"] == hoy_iso]
    if platos_hoy:
        lineas.append("")
        lineas.append(f"🍽️ Hoy ({hoy_iso}) — Jose:")
        lineas.extend(f"  - {item}" for item in platos_hoy[0])

    mensaje = "\n".join(lineas)
    print(mensaje)
    enviar_telegram(mensaje)


if __name__ == "__main__":
    main()
