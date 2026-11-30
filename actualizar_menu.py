from collections import defaultdict
from datetime import date
import io
import json
import os
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup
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
        contenedor =
