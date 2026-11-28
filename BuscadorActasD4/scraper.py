"""Recorrido de enlaces y descarga de PDFs.

Uso:
    python scraper.py run                 # recorre todas las URLs registradas
    python scraper.py add-url "<URL>"     # registra una URL nueva
    python scraper.py list-urls           # muestra las URLs registradas
"""

import argparse
import hashlib
import json
import logging
import re
import sys
import time
import unicodedata
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urldefrag, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import db

# --------------------------------------------------------------------------
# Configuracion (ajustar aqui)
# --------------------------------------------------------------------------
MAX_PROFUNDIDAD = 3            # niveles de enlaces a seguir desde la URL inicial
PAUSA = 0                    # segundos entre solicitudes
TIMEOUT = 30                   # segundos por solicitud
MAX_PAGINAS_POR_URL = 300      # tope de seguridad por cada URL registrada
# Solo se siguen enlaces cuya ruta o texto contengan alguna de estas palabras
# (sin acentos, en minusculas). Ajustar si el sitio usa otros nombres.
PALABRAS_CLAVE = ("acta", "acuerdo", "sesion", "consejo", "historial")
# Paginas de un solo anio, como /2018-3/ o /2005/ (no contienen ninguna palabra clave)
PATRON_PAGINA_ANIO = re.compile(r"^/(19|20)\d{2}(-\d+)?/?$")
PATRON_TEXTO_ANIO = re.compile(r"^(19|20)\d{2}$")
USER_AGENT = "Mozilla/5.0 (compatible; BuscadorActas/0.1; proyecto universitario)"

CARPETA_DESCARGAS = db.BASE_DIR / "downloads"
ARCHIVO_URLS = db.BASE_DIR / "config" / "urls.json"

log = logging.getLogger("scraper")


# --------------------------------------------------------------------------
# URLs registradas (config/urls.json)
# --------------------------------------------------------------------------
def cargar_urls() -> list[str]:
    if not ARCHIVO_URLS.exists():
        return []
    with open(ARCHIVO_URLS, encoding="utf-8") as f:
        return list(json.load(f).get("urls", []))


def guardar_urls(urls: list[str]) -> None:
    ARCHIVO_URLS.parent.mkdir(parents=True, exist_ok=True)
    with open(ARCHIVO_URLS, "w", encoding="utf-8") as f:
        json.dump({"urls": urls}, f, indent=2, ensure_ascii=False)
        f.write("\n")


# --------------------------------------------------------------------------
# Utilidades
# --------------------------------------------------------------------------
def crear_sesion() -> requests.Session:
    """Sesion HTTP con reintentos ante errores temporales."""
    sesion = requests.Session()
    sesion.headers["User-Agent"] = USER_AGENT
    reintentos = Retry(total=3, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504])
    sesion.mount("http://", HTTPAdapter(max_retries=reintentos))
    sesion.mount("https://", HTTPAdapter(max_retries=reintentos))
    return sesion


def es_pdf(url: str) -> bool:
    return urlparse(url).path.lower().endswith(".pdf")


def limpiar_texto(texto: str) -> str:
    return re.sub(r"\s+", " ", texto or "").strip()


def nombre_de_archivo(url: str) -> str:
    """<hash-corto-de-URL>_<nombre>.pdf (evita sobrescribir nombres repetidos)."""
    corto = hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]
    base = unquote(Path(urlparse(url).path).stem) or "acta"
    base = re.sub(r"[^\w\-]+", "_", base).strip("_")[:80] or "acta"
    return f"{corto}_{base}.pdf"


def sin_acentos(texto: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn"
    )


def relacionado_con_actas(url: str, texto: str) -> bool:
    """True si el enlace parece llevar hacia actas (por su ruta o su texto)."""
    ruta = urlparse(url).path.lower()
    if PATRON_PAGINA_ANIO.match(ruta) or PATRON_TEXTO_ANIO.match(texto.strip()):
        return True
    cadena = sin_acentos(f"{ruta} {texto}".lower())
    return any(p in cadena for p in PALABRAS_CLAVE)


# --------------------------------------------------------------------------
# Recorrido
# --------------------------------------------------------------------------
def extraer_enlaces(html: str, base: str) -> list[tuple[str, str]]:
    """Devuelve [(url_absoluta, texto_del_enlace), ...]."""
    sopa = BeautifulSoup(html, "html.parser")
    enlaces = []
    for a in sopa.find_all("a", href=True):
        url, _ = urldefrag(urljoin(base, a["href"].strip()))
        if urlparse(url).scheme in ("http", "https"):
            enlaces.append((url, limpiar_texto(a.get_text(" "))))
    return enlaces


def rastrear(sesion: requests.Session, url_inicial: str) -> dict[str, str]:
    """Recorre desde url_inicial y devuelve {url_pdf: texto_del_enlace}."""
    dominio = urlparse(url_inicial).netloc
    cola = deque([(url_inicial, 0)])
    visitadas = {url_inicial}
    pdfs: dict[str, str] = {}

    while cola and len(visitadas) <= MAX_PAGINAS_POR_URL:
        url, nivel = cola.popleft()
        log.info("Rastreando (nivel %d): %s", nivel, url)
        try:
            resp = sesion.get(url, timeout=TIMEOUT)
            resp.raise_for_status()
        except requests.RequestException as e:
            log.warning("No se pudo abrir %s: %s", url, e)
            time.sleep(PAUSA)
            continue
        time.sleep(PAUSA)

        if "html" not in resp.headers.get("Content-Type", "").lower():
            continue

        for enlace, texto in extraer_enlaces(resp.text, resp.url):
            if es_pdf(enlace):
                # conservamos el primer texto no vacio que se encuentre
                if not pdfs.get(enlace):
                    pdfs[enlace] = texto
            elif (
                nivel < MAX_PROFUNDIDAD
                and enlace not in visitadas
                and urlparse(enlace).netloc == dominio
                and relacionado_con_actas(enlace, texto)
            ):
                visitadas.add(enlace)
                cola.append((enlace, nivel + 1))

    return pdfs


# --------------------------------------------------------------------------
# Descarga
# --------------------------------------------------------------------------
def descargar(sesion: requests.Session, con, url: str, texto: str) -> str:
    """Devuelve 'descargado', 'existente' o 'fallido'."""
    fila = con.execute(
        "SELECT id, ruta_local FROM documentos WHERE url = ?", (url,)
    ).fetchone()

    # Ya registrado Y el archivo sigue en disco -> nada que hacer
    if fila and (db.BASE_DIR / fila["ruta_local"]).exists():
        return "existente"

    CARPETA_DESCARGAS.mkdir(parents=True, exist_ok=True)
    destino = CARPETA_DESCARGAS / nombre_de_archivo(url)
    temporal = destino.with_suffix(".part")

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
        temporal.replace(destino)
    except (requests.RequestException, ValueError, OSError) as e:
        log.warning("Fallo la descarga de %s: %s", url, e)
        temporal.unlink(missing_ok=True)
        return "fallido"

    ruta = destino.relative_to(db.BASE_DIR).as_posix()
    ahora = datetime.now(timezone.utc).isoformat()
    nombre = texto or Path(unquote(urlparse(url).path)).stem

    if fila:
        # Registro existente pero archivo perdido: se re-descargo, hay que re-indexar
        con.execute("DELETE FROM fragmentos WHERE documento_id = ?", (fila["id"],))
        con.execute(
            """UPDATE documentos
               SET ruta_local = ?, hash_contenido = ?, fecha_descarga = ?,
                   estado_indexacion = ?
               WHERE id = ?""",
            (ruta, sha.hexdigest(), ahora, db.PENDIENTE, fila["id"]),
        )
    else:
        con.execute(
            """INSERT INTO documentos
               (url, nombre, ruta_local, hash_contenido, fecha_descarga, estado_indexacion)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (url, nombre, ruta, sha.hexdigest(), ahora, db.PENDIENTE),
        )
    con.commit()
    return "descargado"


# --------------------------------------------------------------------------
# Comandos
# --------------------------------------------------------------------------
def cmd_run(_args) -> int:
    urls = cargar_urls()
    if not urls:
        print('No hay URLs registradas. Agrega una con: python scraper.py add-url "<URL>"')
        return 1

    sesion = crear_sesion()
    con = db.get_connection()
    resumen = {"descargado": 0, "existente": 0, "fallido": 0}
    vistos: set[str] = set()

    for url_inicial in urls:
        print(f"\n== {url_inicial}")
        pdfs = rastrear(sesion, url_inicial)
        print(f"   {len(pdfs)} PDFs encontrados")
        for url_pdf, texto in sorted(pdfs.items()):
            if url_pdf in vistos:
                continue
            vistos.add(url_pdf)
            estado = descargar(sesion, con, url_pdf, texto)
            resumen[estado] += 1
            if estado == "descargado":
                print(f"   + {texto or url_pdf}")
                time.sleep(PAUSA)

    con.close()
    print(
        f"\nResumen: {resumen['descargado']} descargados, "
        f"{resumen['existente']} ya existentes, {resumen['fallido']} fallidos."
    )
    return 0


def cmd_add_url(args) -> int:
    url = args.url.strip()
    partes = urlparse(url)
    if partes.scheme not in ("http", "https") or not partes.netloc:
        print("URL invalida: debe empezar con http:// o https://")
        return 1
    urls = cargar_urls()
    if url in urls:
        print("Esa URL ya estaba registrada.")
        return 0
    urls.append(url)
    guardar_urls(urls)
    print(f"URL agregada ({len(urls)} registradas).")
    return 0


def cmd_list_urls(_args) -> int:
    urls = cargar_urls()
    if not urls:
        print("No hay URLs registradas.")
    for i, u in enumerate(urls, 1):
        print(f"{i}. {u}")
    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Descarga actas en PDF desde sitios web.")
    sub = ap.add_subparsers(dest="comando", required=True)

    sub.add_parser("run", help="recorre las URLs registradas y descarga PDFs nuevos").set_defaults(
        func=cmd_run
    )
    p = sub.add_parser("add-url", help="registra una URL nueva")
    p.add_argument("url")
    p.set_defaults(func=cmd_add_url)
    sub.add_parser("list-urls", help="muestra las URLs registradas").set_defaults(
        func=cmd_list_urls
    )

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())