"""Normalizacion de texto y similitud (Levenshtein).

Por ahora solo contiene normalizar(), que usa indexer.py para guardar el
texto normalizado. La busqueda por similitud se agrega en el siguiente paso.
"""

import re
import unicodedata


def normalizar(texto: str) -> str:
    """Minusculas, sin acentos y con espacios colapsados.

    Se aplica igual a la consulta y a los fragmentos, para que se comparen
    en las mismas condiciones.
    """
    texto = unicodedata.normalize("NFD", texto.lower())
    texto = "".join(c for c in texto if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", texto).strip()
