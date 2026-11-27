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


def extraer_texto_pdf(url_pdf: str) -> str:
    resp = requests.get(url_pdf, timeout=20)
    resp.raise_for_status()
    reader = PdfReader(io.BytesIO(resp.content))
    paginas = []
    for idx, page in enumerate(reader.pages, start=1):
        txt = (page.extract_text() or "").strip()
        if txt:
            paginas.append(f"--- Página {idx} ---\n{txt}")
    return "\n\n".join(paginas)

DIAS_SEMANA = ["LUNES", "MARTES", "MIÉRCOLES", "JUEVES", "VIERNES"]

def parsear_menu_jose(texto_pdf: str, hoy: date) -> list[dict]:
    resp = requests.get(url_pdf, timeout=20)
    resp.raise_for_status()
    registros = []    

    with pdfplumber.open(io.BytesIO(resp.content)) as pdf:
        for page in pdf.pages:
            words = page.extract_words(keep_blank_chars=False)
            if not words:
                continue

            # Localizamos las cabeceras LUNES..VIERNES para definir los límites X de cada columna
            cabeceras = {}
            for w in words:
                txt_up = w["text"].strip().upper()
                if txt_up in DIAS_SEMANA and txt_up not in cabeceras:
                    cabeceras[txt_up] = w

            if len(cabeceras) < 3:
                continue

            # Ordenamos columnas por posición X0
            cols_orden = sorted(cabeceras.items(), key=lambda item: item[1]["x0"])
            rangos_x = []
            for i, (nombre_dia, w_col) in enumerate(cols_orden):
                x_min = w_col["x0"] - 15
                if i + 1 < len(cols_orden):
                    x_max = (w_col["x1"] + cols_orden[i + 1][1]["x0"]) / 2
                else:
                    x_max = page.width
                rangos_x.append((nombre_dia, x_min, x_max))

            # Agrupamos palabras en líneas visuales por coordenada 'top'
            lineas_visuales = []
            for w in sorted(words, key=lambda x: (round(x["top"] / 6), x["x0"])):
                placed = False
                for grupo in lineas_visuales:
                    if abs(grupo[0]["top"] - w["top"]) <= 5:
                        grupo.append(w)
                        placed = True
                        break
                if not placed:
                    lineas_visuales.append([w])

            # Detectamos dónde empieza cada semana (líneas que contienen números de día como 2, 9, 16, 23, 30)
            filas_dias = []
            for idx_l, grupo in enumerate(lineas_visuales):
                nums = [
                    (int(w["text"]), w["x0"])
                    for w in grupo
                    if re.fullmatch(r"\d{1,2}", w["text"].strip()) and 1 <= int(w["text"].strip()) <= 31
                ]
                if len(nums) >= 1 and any(w["text"].strip().upper() in DIAS_SEMANA for w in grupo):
                    filas_dias.append((idx_l, grupo[0]["top"], nums))

            # Para cada bloque de semana (desde su fila de cabecera hasta la siguiente)
            for s_idx, (idx_inicio, top_inicio, nums) in enumerate(filas_dias):
                top_fin = filas_dias[s_idx + 1][1] - 4 if s_idx + 1 < len(filas_dias) else page.height

                # Asociamos cada número de día a su columna más cercana en X
                dia_por_col = {}
                for num_dia, x_num in nums:
                    mejor_col = min(
                        range(len(rangos_x)),
                        key=lambda c: abs(((rangos_x[c][1] + rangos_x[c][2]) / 2) - x_num),
                    )
                    dia_por_col[mejor_col] = num_dia

                # Recogemos el texto de cada columna dentro del rango vertical de esta semana
                platos_col = defaultdict(list)
                for grupo in lineas_visuales:
                    y_mid = sum(w["top"] for w in grupo) / len(grupo)
                    if not (top_inicio + 4 < y_mid < top_fin):
                        continue

                    # Agrupamos palabras de esa línea por columna
                    por_c = defaultdict(list)
                    for w in sorted(grupo, key=lambda x: x["x0"]):
                        texto_w = w["text"].strip()
                        if texto_w.upper() in DIAS_SEMANA:
                            continue
                        cx = (w["x0"] + w["x1"]) / 2
                        for c_idx, (_, x_min, x_max) in enumerate(rangos_x):
                            if x_min <= cx < x_max:
                                por_c[c_idx].append(texto_w)
                                break

                    for c_idx, partes in por_c.items():
                        if c_idx in dia_por_col:
                            linea_limpia = " ".join(partes).strip()
                            if linea_limpia and not re.fullmatch(r"\d{1,2}", linea_limpia):
                                platos_col[c_idx].append(linea_limpia)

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
        texto_jose = extraer_texto_pdf(enlaces_jose[0])
        menu_jose = parsear_menu_jose(enlaces_jose[0], hoy)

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
