"""Descarga PDFs desde una pagina web.

Uso basico:
    python src/descargar.py https://ejemplo.com/documentos
    python src/descargar.py https://ejemplo.com/documentos --profundidad 2

Que hace:
  1. Entra a la URL y busca enlaces a PDFs.
  2. Opcionalmente sigue enlaces internos del mismo sitio (--profundidad).
  3. Descarga cada PDF una sola vez (registro en SQLite) y verifica que
     realmente sea un PDF.
"""

import argparse
import hashlib
import re
import sqlite3
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urldefrag, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

USER_AGENT = "Mozilla/5.0 (compatible; BuscadorPDF/0.1)"
TIMEOUT = 30  # segundos


# --------------------------------------------------------------------------
# Utilidades
# --------------------------------------------------------------------------
def crear_sesion() -> requests.Session:
    """Sesion HTTP con reintentos automaticos ante errores temporales."""
    sesion = requests.Session()
    sesion.headers["User-Agent"] = USER_AGENT
    reintentos = Retry(
        total=3,
        backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
    )
    sesion.mount("http://", HTTPAdapter(max_retries=reintentos))
    sesion.mount("https://", HTTPAdapter(max_retries=reintentos))
    return sesion


def abrir_registro(ruta_db: Path) -> sqlite3.Connection:
    ruta_db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(ruta_db)
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS descargas (
            url     TEXT PRIMARY KEY,
            archivo TEXT NOT NULL,
            sha256  TEXT NOT NULL,
            fecha   TEXT NOT NULL
        )
        """
    )
    con.commit()
    return con


def nombre_seguro(url: str) -> str:
    """Saca un nombre de archivo valido a partir de la URL."""
    nombre = unquote(Path(urlparse(url).path).name) or "documento.pdf"
    nombre = re.sub(r"[^\w.\- ]", "_", nombre).strip()
    if not nombre.lower().endswith(".pdf"):
        nombre += ".pdf"
    return nombre


def es_url_pdf(url: str) -> bool:
    return urlparse(url).path.lower().endswith(".pdf")


# --------------------------------------------------------------------------
# Busqueda de enlaces
# --------------------------------------------------------------------------
def extraer_enlaces(html: str, base: str) -> tuple[set[str], set[str]]:
    """Devuelve (enlaces_a_pdf, enlaces_a_otras_paginas)."""
    sopa = BeautifulSoup(html, "html.parser")
    pdfs, paginas = set(), set()
    for a in sopa.find_all("a", href=True):
        url, _ = urldefrag(urljoin(base, a["href"]))
        if urlparse(url).scheme not in ("http", "https"):
            continue
        (pdfs if es_url_pdf(url) else paginas).add(url)
    return pdfs, paginas


def encontrar_pdfs(
    sesion: requests.Session,
    url_inicial: str,
    profundidad: int,
    max_paginas: int,
    pausa: float,
) -> set[str]:
    """Recorre la pagina (y paginas internas) buscando enlaces a PDFs."""
    dominio = urlparse(url_inicial).netloc
    cola = deque([(url_inicial, 0)])
    vistas = {url_inicial}
    pdfs: set[str] = set()

    while cola and len(vistas) <= max_paginas:
        url, nivel = cola.popleft()
        print(f"[rastreo] nivel {nivel}: {url}")
        try:
            resp = sesion.get(url, timeout=TIMEOUT)
            resp.raise_for_status()
        except requests.RequestException as e:
            print(f"  ! no se pudo abrir: {e}")
            continue

        if "html" not in resp.headers.get("Content-Type", "").lower():
            continue

        nuevos_pdfs, paginas = extraer_enlaces(resp.text, resp.url)
        pdfs |= nuevos_pdfs

        if nivel < profundidad:
            for p in paginas:
                if urlparse(p).netloc == dominio and p not in vistas:
                    vistas.add(p)
                    cola.append((p, nivel + 1))
        time.sleep(pausa)

    return pdfs


# --------------------------------------------------------------------------
# Descarga
# --------------------------------------------------------------------------
def descargar_pdf(
    sesion: requests.Session, url: str, carpeta: Path, con: sqlite3.Connection
) -> str:
    """Descarga un PDF. Devuelve: 'nuevo', 'ya_descargado', 'duplicado' o 'error'."""
    if con.execute("SELECT 1 FROM descargas WHERE url = ?", (url,)).fetchone():
        return "ya_descargado"

    carpeta.mkdir(parents=True, exist_ok=True)
    temporal = carpeta / f".tmp_{hashlib.md5(url.encode()).hexdigest()}"

    try:
        sha = hashlib.sha256()
        primer_bloque = True
        with sesion.get(url, stream=True, timeout=TIMEOUT) as resp:
            resp.raise_for_status()
            with open(temporal, "wb") as f:
                for bloque in resp.iter_content(chunk_size=64 * 1024):
                    if primer_bloque:
                        if not bloque.startswith(b"%PDF"):
                            raise ValueError("el archivo no es un PDF valido")
                        primer_bloque = False
                    sha.update(bloque)
                    f.write(bloque)
        if primer_bloque:
            raise ValueError("respuesta vacia")
    except (requests.RequestException, ValueError, OSError) as e:
        print(f"  ! error con {url}: {e}")
        temporal.unlink(missing_ok=True)
        return "error"

    huella = sha.hexdigest()

    # Mismo contenido bajo otra URL -> no lo guardamos dos veces
    if con.execute("SELECT 1 FROM descargas WHERE sha256 = ?", (huella,)).fetchone():
        temporal.unlink()
        con.execute(
            "INSERT INTO descargas VALUES (?, ?, ?, ?)",
            (url, "(duplicado)", huella, datetime.now(timezone.utc).isoformat()),
        )
        con.commit()
        return "duplicado"

    destino = carpeta / nombre_seguro(url)
    if destino.exists():  # mismo nombre, distinto contenido
        destino = carpeta / f"{destino.stem}_{huella[:8]}.pdf"
    temporal.rename(destino)

    con.execute(
        "INSERT INTO descargas VALUES (?, ?, ?, ?)",
        (url, destino.name, huella, datetime.now(timezone.utc).isoformat()),
    )
    con.commit()
    return "nuevo"


# --------------------------------------------------------------------------
# Programa principal
# --------------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser(description="Descarga PDFs desde una pagina web.")
    ap.add_argument("url", help="URL de la pagina donde estan los PDFs")
    ap.add_argument("--salida", default="data/pdfs", help="carpeta de destino")
    ap.add_argument("--db", default="data/registro.db", help="base de datos de registro")
    ap.add_argument(
        "--profundidad",
        type=int,
        default=0,
        help="0 = solo la URL dada; 1 = tambien paginas enlazadas; etc.",
    )
    ap.add_argument("--max-paginas", type=int, default=100, help="tope de paginas a rastrear")
    ap.add_argument("--pausa", type=float, default=1.0, help="segundos entre peticiones")
    args = ap.parse_args()

    sesion = crear_sesion()
    con = abrir_registro(Path(args.db))

    pdfs = encontrar_pdfs(sesion, args.url, args.profundidad, args.max_paginas, args.pausa)
    print(f"\nSe encontraron {len(pdfs)} enlaces a PDF.\n")

    conteo = {"nuevo": 0, "ya_descargado": 0, "duplicado": 0, "error": 0}
    for i, url in enumerate(sorted(pdfs), 1):
        print(f"[{i}/{len(pdfs)}] {url}")
        estado = descargar_pdf(sesion, url, Path(args.salida), con)
        conteo[estado] += 1
        if estado == "nuevo":
            time.sleep(args.pausa)

    print(
        f"\nListo: {conteo['nuevo']} nuevos, {conteo['ya_descargado']} ya estaban, "
        f"{conteo['duplicado']} duplicados, {conteo['error']} con error."
    )
    con.close()


if __name__ == "__main__":
    main()
