"""Conexion y esquema de la base de datos SQLite.

Tablas:
  documentos: un registro por PDF descargado.
  fragmentos: texto extraido de cada documento (lo llena indexer.py).
"""

import sqlite3
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "data" / "actas.db"

# Valores posibles de documentos.estado_indexacion
PENDIENTE = "pendiente"
INDEXADO = "indexado"
SIN_TEXTO = "sin_texto"
ERROR = "error"

ESQUEMA = """
CREATE TABLE IF NOT EXISTS documentos (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    url               TEXT NOT NULL UNIQUE,   -- URL original del PDF
    nombre            TEXT NOT NULL,          -- texto del enlace (nombre del acta)
    ruta_local        TEXT NOT NULL,          -- relativa a la raiz del proyecto
    hash_contenido    TEXT NOT NULL,          -- sha256 del archivo
    fecha_descarga    TEXT NOT NULL,          -- ISO 8601, UTC
    estado_indexacion TEXT NOT NULL DEFAULT 'pendiente'
);

CREATE TABLE IF NOT EXISTS fragmentos (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    documento_id       INTEGER NOT NULL REFERENCES documentos(id) ON DELETE CASCADE,
    pagina             INTEGER NOT NULL,
    texto              TEXT NOT NULL,         -- texto original
    texto_normalizado  TEXT NOT NULL          -- minusculas, sin acentos
);

CREATE INDEX IF NOT EXISTS idx_fragmentos_documento ON fragmentos(documento_id);
CREATE INDEX IF NOT EXISTS idx_documentos_estado ON documentos(estado_indexacion);
"""


def get_connection() -> sqlite3.Connection:
    """Abre la base (creandola si no existe) y devuelve la conexion."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(ESQUEMA)
    return con


if __name__ == "__main__":
    get_connection().close()
    print(f"Base de datos lista en {DB_PATH}")
