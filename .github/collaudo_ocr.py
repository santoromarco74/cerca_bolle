"""Collaudo OCR del pacchetto Windows: usato da .github/workflows/build-windows.yml.

    python collaudo_ocr.py genera <cartella>   crea due bolle di prova in TIF
    python collaudo_ocr.py web <cartella>      carica la prima nel server in ascolto e verifica

Usa solo la libreria standard e Pillow, mai bolle_core: ciò che si verifica è
l'eseguibile impacchettato, non i sorgenti.
"""

import base64
import json
import os
import sys
import urllib.parse
import urllib.request
import uuid

from PIL import Image, ImageDraw, ImageFont

SERVER = "http://127.0.0.1:8000"
CREDENZIALI = base64.b64encode(b"collaudo:provaprova1").decode()

BOLLE = {
    "bolla_web.tif": ("003382", [
        ("104233", "FRIGGITRICE AD ARIA NERA 4 LITRI"),
        ("558901", "BOLLITORE ELETTRICO ACCIAIO 1500W"),
        ("730416", "ASPIRAPOLVERE SENZA FILO BIANCO"),
    ]),
    "bolla_cli.tif": ("003383", [
        ("220145", "TOSTAPANE DOPPIA FESSURA ROSSO"),
        ("481267", "MACCHINA CAFFE CON MACINA"),
        ("917530", "FRULLATORE DA CUCINA 800W"),
    ]),
}

def carattere():
    for percorso in (r"C:\Windows\Fonts\arial.ttf",
                     "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if os.path.isfile(percorso):
            return ImageFont.truetype(percorso, 40)
    raise SystemExit("nessun carattere TrueType trovato per generare la bolla di prova")

def genera(cartella):
    font = carattere()
    for nome, (numero, righe) in BOLLE.items():
        img = Image.new("L", (1654, 600), 255)
        dis = ImageDraw.Draw(img)
        dis.text((100, 80), f"DOCUMENTO DI TRASPORTO {numero} Pg 1 del 21/01/2026", font=font, fill=0)
        for i, (codice, descrizione) in enumerate(righe):
            dis.text((100, 220 + i * 90), f"{codice} {descrizione}", font=font, fill=0)
        img.save(os.path.join(cartella, nome), compression="tiff_lzw")
        print(f"creata {nome}")

def chiama(percorso, dati=None, tipo=None):
    richiesta = urllib.request.Request(SERVER + percorso, data=dati)
    richiesta.add_header("Authorization", "Basic " + CREDENZIALI)
    if tipo:
        richiesta.add_header("Content-Type", tipo)
    with urllib.request.urlopen(richiesta, timeout=120) as risposta:
        return risposta.read()

def verifica(condizione, messaggio):
    if not condizione:
        raise SystemExit("COLLAUDO OCR FALLITO: " + messaggio)

def web(cartella):
    nome = "bolla_web.tif"
    numero, righe = BOLLE[nome]
    confine = uuid.uuid4().hex
    with open(os.path.join(cartella, nome), "rb") as f:
        contenuto = f.read()
    corpo = (f"--{confine}\r\n"
             f'Content-Disposition: form-data; name="files"; filename="{nome}"\r\n'
             f"Content-Type: image/tiff\r\n\r\n").encode() + contenuto + f"\r\n--{confine}--\r\n".encode()

    esito = json.loads(chiama("/api/upload", corpo, f"multipart/form-data; boundary={confine}"))[0]
    print("upload:", esito)
    verifica(esito.get("stato") == "ok", f"indicizzazione non riuscita: {esito.get('stato')}")
    verifica(esito["bolla"] == numero, f"numero bolla letto {esito['bolla']!r}, atteso {numero!r}")
    verifica(esito["data"] == "21/01/2026", f"data letta {esito['data']!r}")
    verifica(esito["righe"] == len(righe), f"righe articolo lette {esito['righe']}, attese {len(righe)}")

    for codice, descrizione in righe:
        parola = descrizione.split()[0].lower()
        trovati = json.loads(chiama("/api/cerca?q=" + urllib.parse.quote(parola)))["risultati"]
        esatti = [r["codice"] for r in trovati if r["tipo"] == "esatto"]
        verifica(codice in esatti, f"cercando {parola!r} non trovo l'articolo {codice}: {trovati}")
    print(f"ricerca: trovati tutti i {len(righe)} articoli")

    png = chiama(f"/api/pagina?id={esito['doc_id']}&n=1")
    verifica(png.startswith(b"\x89PNG"), "la pagina del visualizzatore non è un PNG")
    print(f"visualizzatore: PNG di {len(png) // 1024} KB")

if __name__ == "__main__":
    {"genera": genera, "web": web}[sys.argv[1]](sys.argv[2])
