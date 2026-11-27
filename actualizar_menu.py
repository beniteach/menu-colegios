from datetime import date
import io
from pypdf import PdfReader
import os
import re
from urllib.parse import urljoin
import requests
from bs4 import BeautifulSoup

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

import json


def parsear_menu_jose(texto_pdf: str, hoy: date) -> list[dict]:
    lineas = [l.strip() for l in texto_pdf.splitlines() if l.strip()]
    registros = []
    dias_semana_actual: list[int] = []
    elementos_semana: list[str] = []

    def volcar_semana(dias: list[int], elementos: list[str]) -> None:
        if not dias or not elementos:
            return
        n_dias = len(dias)
        # Agrupamos los elementos en bloques del tamaño de la semana (p. ej., 5 días: L a V)
        bloques = [elementos[i : i + n_dias] for i in range(0, len(elementos), n_dias)]
        for idx_dia, dia in enumerate(dias):
            try:
                fecha_iso = date(hoy.year, hoy.month, dia).isoformat()
            except ValueError:
                continue
            platos_dia = []
            for bloque in bloques:
                if idx_dia < len(bloque) and bloque[idx_dia]:
                    platos_dia.append(bloque[idx_dia])
            registros.append({
                "fecha": fecha_iso,
                "colegio": "jose",
                "menu": platos_dia,
            })

    for linea in lineas:
        if linea.startswith("--- Página"):
            continue
        # Detecta una línea de días de la semana, como "2 3 4 5 6" o "9 10 11 12 13"
        if re.fullmatch(r"(?:\d{1,2}\s+){2,6}\d{1,2}", linea):
            volcar_semana(dias_semana_actual, elementos_semana)
            dias_semana_actual = [int(x) for x in linea.split()]
            elementos_semana = []
        elif dias_semana_actual:
            elementos_semana.append(linea)

    volcar_semana(dias_semana_actual, elementos_semana)
    return registros


def main() -> None:
    hoy = date.today()
    mes_etiqueta = f"{MESES_ES[hoy.month].capitalize()} {hoy.year} ({hoy.strftime('%y_%m')})"

    enlaces_adriana = buscar_menu_adriana(hoy)
    enlaces_jose = buscar_menu_jose(hoy)
    if enlaces_jose:
        texto_jose = extraer_texto_pdf(enlaces_jose[0])
        menu_jose = parsear_menu_jose(texto_jose, hoy)

    with open("menu.json", "w", encoding="utf-8") as f:
        json.dump(menu_jose, f, ensure_ascii=False, indent=2)

    hoy_iso = hoy.isoformat()
    platos_hoy = [r["menu"] for r in menu_jose if r["fecha"] == hoy_iso]
    if platos_hoy:
        lineas.append("")
        lineas.append(f"🍽️ Hoy ({hoy_iso}) — Jose:")
        lineas.extend(f"  - {item}" for item in platos_hoy[0])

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

    mensaje = "\n".join(lineas)
    print(mensaje)
    enviar_telegram(mensaje)


if __name__ == "__main__":
    main()
