"""Extraccion de texto e indexacion de los PDFs descargados.

Uso:
    python indexer.py          # indexa solo los documentos pendientes
    python indexer.py --todo   # vuelve a indexar todos

Para cada PDF: extrae el texto pagina por pagina, lo divide en fragmentos y
lo guarda en la tabla `fragmentos` junto con su version normalizada.
"""

import argparse
import re
import sys

import db
from search import normalizar

try:
    import pymupdf
except ImportError:  # versiones antiguas de PyMuPDF
    import fitz as pymupdf

# --------------------------------------------------------------------------
# Configuracion (ajustar aqui)
# --------------------------------------------------------------------------
MAX_CARACTERES = 1200          # tamano maximo de un fragmento
SOLAPE = 200                   # caracteres que se repiten entre fragmentos contiguos
MIN_CARACTERES_TOTALES = 30    # por debajo de esto el PDF se considera sin texto


# --------------------------------------------------------------------------
# Extraccion y division
# --------------------------------------------------------------------------
def extraer_paginas(ruta) -> list[tuple[int, str]]:
    """Devuelve [(numero_de_pagina, texto), ...] empezando en la pagina 1."""
    with pymupdf.open(ruta) as doc:
        return [(n, pagina.get_text("text")) for n, pagina in enumerate(doc, 1)]


def dividir(texto: str) -> list[str]:
    """Divide el texto de una pagina en fragmentos de hasta MAX_CARACTERES.

    Corta en limites de palabra y deja un solape entre fragmentos contiguos,
    para que una frase partida por el corte aparezca completa en alguno.
    """
    texto = re.sub(r"\s+", " ", texto).strip()
    if not texto:
        return []
    if len(texto) <= MAX_CARACTERES:
        return [texto]

    palabras = texto.split(" ")
    n = len(palabras)
    fragmentos = []
    inicio = 0
    while inicio < n:
        fin, largo = inicio, 0
        while fin < n and largo + len(palabras[fin]) + 1 <= MAX_CARACTERES:
            largo += len(palabras[fin]) + 1
            fin += 1
        if fin == inicio:  # una "palabra" mas larga que el maximo
            fin = inicio + 1
        fragmentos.append(" ".join(palabras[inicio:fin]))
        if fin >= n:
            break
        # retroceder ~SOLAPE caracteres para el siguiente fragmento
        nuevo, retro = fin, 0
        while nuevo > inicio + 1 and retro < SOLAPE:
            nuevo -= 1
            retro += len(palabras[nuevo]) + 1
        inicio = nuevo
    return fragmentos


# --------------------------------------------------------------------------
# Indexacion
# --------------------------------------------------------------------------
def indexar_documento(con, doc) -> str:
    """Indexa un documento y devuelve su nuevo estado."""
    ruta = db.BASE_DIR / doc["ruta_local"]
    if not ruta.exists():
        print(f"   ! no existe el archivo {doc['ruta_local']}")
        return db.ERROR

    try:
        paginas = extraer_paginas(ruta)
    except Exception as e:  # PDF danado, cifrado, etc.
        print(f"   ! no se pudo leer {doc['ruta_local']}: {e}")
        return db.ERROR

    filas = []
    for numero, texto in paginas:
        for fragmento in dividir(texto):
            filas.append((doc["id"], numero, fragmento, normalizar(fragmento)))

    con.execute("DELETE FROM fragmentos WHERE documento_id = ?", (doc["id"],))
    if sum(len(f[2]) for f in filas) < MIN_CARACTERES_TOTALES:
        return db.SIN_TEXTO  # probablemente escaneado (solo imagen)

    con.executemany(
        "INSERT INTO fragmentos (documento_id, pagina, texto, texto_normalizado) "
        "VALUES (?, ?, ?, ?)",
        filas,
    )
    return db.INDEXADO


def main() -> int:
    ap = argparse.ArgumentParser(description="Extrae e indexa el texto de los PDFs.")
    ap.add_argument("--todo", action="store_true", help="reindexar todos los documentos")
    args = ap.parse_args()

    con = db.get_connection()
    if args.todo:
        con.execute("UPDATE documentos SET estado_indexacion = ?", (db.PENDIENTE,))
        con.commit()

    pendientes = con.execute(
        "SELECT id, nombre, ruta_local FROM documentos "
        "WHERE estado_indexacion = ? ORDER BY id",
        (db.PENDIENTE,),
    ).fetchall()

    if not pendientes:
        print("No hay documentos pendientes de indexar.")
        return 0

    resumen = {db.INDEXADO: 0, db.SIN_TEXTO: 0, db.ERROR: 0}
    problemas = []
    for i, doc in enumerate(pendientes, 1):
        print(f"[{i}/{len(pendientes)}] {doc['nombre']}")
        estado = indexar_documento(con, doc)
        con.execute(
            "UPDATE documentos SET estado_indexacion = ? WHERE id = ?", (estado, doc["id"])
        )
        con.commit()
        resumen[estado] += 1
        if estado != db.INDEXADO:
            problemas.append((estado, doc["nombre"], doc["ruta_local"]))

    print(
        f"\nResumen: {resumen[db.INDEXADO]} indexados, "
        f"{resumen[db.SIN_TEXTO]} sin texto, {resumen[db.ERROR]} con error."
    )
    if problemas:
        print("\nPDFs que no se pudieron indexar:")
        for estado, nombre, ruta in problemas:
            etiqueta = "sin texto (posible escaneo)" if estado == db.SIN_TEXTO else "error"
            print(f"  - {nombre} [{etiqueta}] -> {ruta}")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
