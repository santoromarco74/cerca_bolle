#!/usr/bin/env python3
"""bolle_core.py — logica condivisa tra cerca_bolle.py (CLI) e app_bolle.py (web).

OCR, parsing (regex tarate sul layout GAER), schema database e ricerca fuzzy
trigram: tutto ciò che le due interfacce usano identico vive qui, per evitare
di doverlo tenere allineato a mano in due file.
"""

import hashlib
import hmac
import os
import re
import secrets
import shutil as _shutil
import sqlite3
import sys
from pathlib import Path

from PIL import Image
import pytesseract

DB_PATH = "bolle.db"
LANG = "ita"

# Tesseract avvia thread OpenMP in attesa attiva: con più OCR in parallelo si
# contendono i core e ogni pagina passa da ~1,4 s a oltre un minuto. Un thread
# per processo non costa nulla su una pagina singola e scala con i processi.
os.environ.setdefault("OMP_THREAD_LIMIT", "1")

# --- Rilevamento Tesseract su Windows -------------------------------------
# pytesseract e' solo un wrapper: serve tesseract.exe installato.
# La cartella "tesseract" accanto all'eseguibile (pacchetto PyInstaller) ha la
# precedenza su tutto: un Tesseract già presente sul PC potrebbe non avere
# l'italiano. Senza pacchetto si usa quello nel PATH o nei percorsi tipici.
def _cartella_pacchetto() -> Path:
    if getattr(sys, "frozen", False):
        # PyInstaller: _MEIPASS con --onefile, altrimenti la cartella del .exe
        return Path(getattr(sys, "_MEIPASS", None) or sys.executable).parent
    return Path(__file__).resolve().parent

# --- Cartella dei dati nel pacchetto ----------------------------------------
# web\ e cli\ sono affiancate: i dati stanno nella cartella che le contiene,
# così i due exe vedono lo stesso archivio da qualunque cartella li si avvii.
# Si cambia cartella, invece di rendere assoluti i percorsi, perché bolle.db
# registra i file come "archivio_bolle\..." e l'archivio resta spostabile.
def _cartella_dati(cartella_exe: Path) -> Path:
    return cartella_exe.parent if cartella_exe.name.lower() in ("web", "cli") else cartella_exe

CARTELLA_AVVIO = None
if getattr(sys, "frozen", False):
    CARTELLA_AVVIO = Path.cwd()
    os.chdir(_cartella_dati(_cartella_pacchetto()))

def percorso_utente(percorso: str) -> Path:
    """Un percorso scritto dall'utente, relativo alla cartella da cui ha lanciato il comando."""
    return CARTELLA_AVVIO / percorso if CARTELLA_AVVIO else Path(percorso)

def _rileva_tesseract():
    if os.name != "nt":
        return
    incluso = _cartella_pacchetto() / "tesseract" / "tesseract.exe"
    if incluso.is_file():
        pytesseract.pytesseract.tesseract_cmd = str(incluso)
        # una vecchia installazione può averlo lasciato puntato ai propri dati
        os.environ.pop("TESSDATA_PREFIX", None)
        return
    if not _shutil.which("tesseract"):
        candidati = [
            r"C:\Program Files\Tesseract-OCR\tesseract.exe",
            r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe"),
            os.path.expandvars(r"%LOCALAPPDATA%\Tesseract-OCR\tesseract.exe"),
        ]
        for c in candidati:
            if os.path.isfile(c):
                pytesseract.pytesseract.tesseract_cmd = c
                return
        raise SystemExit(
            "Tesseract non trovato. Installalo da "
            "https://github.com/UB-Mannheim/tesseract/wiki "
            "(spuntando la lingua Italian) oppure imposta manualmente "
            "pytesseract.pytesseract.tesseract_cmd nello script."
        )

_rileva_tesseract()

# ---------------------------------------------------------------- database

def apri_db(db_path: str = DB_PATH) -> sqlite3.Connection:
    con = sqlite3.connect(db_path)
    # con più upload concorrenti (thread separati) può capitare che due scritture
    # si sovrappongano: aspetta invece di fallire subito con "database is locked"
    con.execute("PRAGMA busy_timeout = 5000")
    con.executescript("""
        CREATE TABLE IF NOT EXISTS documenti (
            id INTEGER PRIMARY KEY,
            file_path TEXT UNIQUE,
            numero_bolla TEXT,
            data_bolla TEXT,
            pagine INTEGER,
            testo_completo TEXT
        );
        CREATE TABLE IF NOT EXISTS righe (
            id INTEGER PRIMARY KEY,
            doc_id INTEGER REFERENCES documenti(id) ON DELETE CASCADE,
            pagina INTEGER,
            codice TEXT,
            descrizione TEXT
        );
        -- Indice fuzzy: trigram = tollera errori OCR (0/O, l/1, lettere mangiate)
        CREATE VIRTUAL TABLE IF NOT EXISTS righe_fts USING fts5(
            descrizione, content='righe', content_rowid='id',
            tokenize='trigram'
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS documenti_fts USING fts5(
            testo_completo, content='documenti', content_rowid='id',
            tokenize='trigram'
        );
        CREATE TRIGGER IF NOT EXISTS righe_ai AFTER INSERT ON righe BEGIN
            INSERT INTO righe_fts(rowid, descrizione) VALUES (new.id, new.descrizione);
        END;
        CREATE TRIGGER IF NOT EXISTS righe_ad AFTER DELETE ON righe BEGIN
            INSERT INTO righe_fts(righe_fts, rowid, descrizione)
            VALUES ('delete', old.id, old.descrizione);
        END;
        CREATE TRIGGER IF NOT EXISTS doc_ai AFTER INSERT ON documenti BEGIN
            INSERT INTO documenti_fts(rowid, testo_completo) VALUES (new.id, new.testo_completo);
        END;
        CREATE TRIGGER IF NOT EXISTS doc_ad AFTER DELETE ON documenti BEGIN
            INSERT INTO documenti_fts(documenti_fts, rowid, testo_completo)
            VALUES ('delete', old.id, old.testo_completo);
        END;
        CREATE TABLE IF NOT EXISTS utenti (
            username TEXT PRIMARY KEY,
            salt TEXT NOT NULL,
            hash TEXT NOT NULL
        );
    """)
    return con

# ---------------------------------------------------------------- utenti

# PBKDF2-HMAC-SHA256 con salt casuale per utente: nessuna dipendenza esterna
# (bcrypt/argon2 sarebbero preferibili ma richiederebbero un pacchetto in più
# per un archivio interno a un reparto — questo è comunque robusto contro
# rainbow table e attacchi a forza bruta offline).
_ITERAZIONI_HASH = 200_000

def _hash_password(password: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _ITERAZIONI_HASH)

def crea_utente(con: sqlite3.Connection, username: str, password: str):
    salt = secrets.token_bytes(16)
    hash_ = _hash_password(password, salt)
    con.execute(
        "INSERT INTO utenti(username, salt, hash) VALUES (?,?,?) "
        "ON CONFLICT(username) DO UPDATE SET salt=excluded.salt, hash=excluded.hash",
        (username, salt.hex(), hash_.hex()),
    )
    con.commit()

def elimina_utente(con: sqlite3.Connection, username: str) -> bool:
    cur = con.execute("DELETE FROM utenti WHERE username = ?", (username,))
    con.commit()
    return cur.rowcount > 0

def lista_utenti(con: sqlite3.Connection) -> list[str]:
    return [r[0] for r in con.execute("SELECT username FROM utenti ORDER BY username")]

# HTTP Basic rimanda la password a ogni richiesta e PBKDF2 costa ~59 ms: si
# ricorda quindi l'impronta (HMAC con chiave casuale del processo) delle password
# già verificate. La chiave include salt e hash letti dal database a ogni
# chiamata, perciò password cambiata o utente rimosso (anche da un altro
# processo, come la CLI) hanno effetto subito, senza attendere una scadenza.
_CHIAVE_CACHE = secrets.token_bytes(32)
_MAX_VERIFICATE = 256
_verificate: dict[tuple[str, str, str], bytes] = {}

def verifica_utente(con: sqlite3.Connection, username: str, password: str) -> bool:
    row = con.execute("SELECT salt, hash FROM utenti WHERE username = ?", (username,)).fetchone()
    if not row:
        # calcola comunque un hash "a vuoto" con lo stesso costo: evita che il
        # tempo di risposta riveli se lo username esiste o no
        _hash_password(password, secrets.token_bytes(16))
        return False
    salt_hex, hash_hex = row
    impronta = hmac.digest(_CHIAVE_CACHE, password.encode("utf-8"), "sha256")
    chiave = (username, salt_hex, hash_hex)
    nota = _verificate.get(chiave)
    if nota is not None and hmac.compare_digest(nota, impronta):
        return True
    calcolato = _hash_password(password, bytes.fromhex(salt_hex))
    if not hmac.compare_digest(calcolato, bytes.fromhex(hash_hex)):
        return False
    if len(_verificate) >= _MAX_VERIFICATE:
        _verificate.clear()
    _verificate[chiave] = impronta
    return True

# ---------------------------------------------------------------- OCR

def ocr_pagine(path: Path) -> list[str]:
    """Restituisce una lista di stringhe, una per pagina."""
    ext = path.suffix.lower()
    pagine = []
    if ext in (".tif", ".tiff", ".png", ".jpg", ".jpeg"):
        img = Image.open(path)
        n = getattr(img, "n_frames", 1)
        for i in range(n):
            img.seek(i)
            pagine.append(pytesseract.image_to_string(img.convert("L"), lang=LANG))
    elif ext == ".pdf":
        import fitz  # pymupdf
        doc = fitz.open(path)
        for page in doc:
            testo = page.get_text().strip()
            if len(testo) > 50:          # PDF nativo: testo già presente
                pagine.append(testo)
            else:                        # PDF scansionato: rasterizza e OCR
                pix = page.get_pixmap(dpi=200)
                img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                pagine.append(pytesseract.image_to_string(img.convert("L"), lang=LANG))
    else:
        raise ValueError(f"Formato non supportato: {ext}")
    return pagine

# ---------------------------------------------------------------- parsing

# Riga articolo: codice numerico 5-7 cifre a inizio riga + descrizione
RE_RIGA = re.compile(r"^\s*(\d{5,7})\s+(.{8,})$")
# Numero e data bolla (adatta ai tuoi fornitori se serve)
RE_NUMERO = re.compile(r"\b(\d{6})\s*(?:Pg|PG|pag)", re.IGNORECASE)
RE_DATA = re.compile(r"\b(\d{2}/\d{2}/\d{4})\b")

def estrai_metadati(testo: str) -> tuple[str | None, str | None]:
    num = RE_NUMERO.search(testo)
    data = RE_DATA.search(testo)
    return (num.group(1) if num else None, data.group(1) if data else None)

def estrai_righe(testo: str) -> list[tuple[str, str]]:
    righe = []
    for line in testo.splitlines():
        m = RE_RIGA.match(line)
        if m:
            desc = re.sub(r"\s+", " ", m.group(2)).strip()
            # scarta righe che sono chiaramente ordini/riferimenti, non articoli
            if not desc.lower().startswith(("ordine", "rif.", "n.ro")):
                righe.append((m.group(1), desc))
    return righe

# ---------------------------------------------------------------- indicizzazione

ESTENSIONI_SUPPORTATE = (".tif", ".tiff", ".pdf", ".png", ".jpg", ".jpeg")

def trova_file(percorso: Path) -> list[Path]:
    """File indicizzabili in un percorso: se è una cartella, la scansiona ricorsivamente."""
    if percorso.is_dir():
        return sorted(f for f in percorso.rglob("*") if f.suffix.lower() in ESTENSIONI_SUPPORTATE)
    return [percorso]

def indicizza_file(con: sqlite3.Connection, path: Path) -> dict:
    """OCR + parsing + inserimento di un singolo file. Comune a CLI e web."""
    if con.execute("SELECT 1 FROM documenti WHERE file_path=?", (str(path),)).fetchone():
        return {"file": path.name, "stato": "già indicizzato"}

    pagine = ocr_pagine(path)
    testo = "\n".join(pagine)
    numero, data = estrai_metadati(testo)
    cur = con.execute(
        "INSERT INTO documenti(file_path, numero_bolla, data_bolla, pagine, testo_completo) "
        "VALUES (?,?,?,?,?)", (str(path), numero, data, len(pagine), testo))
    doc_id = cur.lastrowid
    n_righe = 0
    for n_pag, t in enumerate(pagine, 1):
        for codice, desc in estrai_righe(t):
            con.execute("INSERT INTO righe(doc_id, pagina, codice, descrizione) VALUES (?,?,?,?)",
                        (doc_id, n_pag, codice, desc))
            n_righe += 1
    con.commit()
    return {"file": path.name, "stato": "ok", "doc_id": doc_id,
            "bolla": numero, "data": data, "pagine": len(pagine), "righe": n_righe}

# ---------------------------------------------------------------- ricerca fuzzy

def trigrammi(s: str) -> set:
    s = "  " + re.sub(r"\s+", " ", s.lower().strip()) + " "
    return {s[i:i + 3] for i in range(len(s) - 2)}
