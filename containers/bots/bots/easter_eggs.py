"""Fixed jokes that answer before the model does: free, always complete, never invented."""
import re

from . import text

# Folded text. «a cuanto» needs what is being sold: «a cuanto estamos» asks for the date.
_PRICE_RE = re.compile(
    r'\bcuanto (?:me |te |nos )?(?:cuestan?|costaria|valen?|cobras?|cobran|salen?)\b'
    r'|\ba cuanto (?:el|la|los|las|un|una|tienes?|tienen|das?|dan|me|vendes?|venden)\b'
    r'|\b(?:que|cual es el|cuales son los) precios?\b|\bprecios? (?:de|del|tiene|tienen)\b|^\W*precios?\W*$'
    r'|\bhow much (?:is|are|does|do (?:the|these|those)|for)\b|\b(?:what\'?s|what is) the price\b|\bprices?\?')
_ENGLISH_RE = re.compile(r'\b(?:how much|what|price|prices)\b')

# Plain ASCII like every local line: the client font has no guarantee beyond it.
PRICE_LINES = ('Aqui somos comunistas, pero no le digas a nadie...', 'Shh... aqui todo es de todos. No le digas a nadie.',
               'Precios? Somos una isla comunista, guarda el secreto.')
PRICE_LINES_EN = ("We're communists here, but don't tell anyone...", 'Shh... here everything is shared. Tell no one.')


def asks_price(message):
    return bool(message) and bool(_PRICE_RE.search(text.fold(message)))


def price_line(message, rng, heard=()):
    """One line in the player's language, not the one another penguin just said."""
    lines = PRICE_LINES_EN if _ENGLISH_RE.search(text.fold(message)) else PRICE_LINES
    said = {line for _name, line in heard}
    return rng.choice([line for line in lines if line not in said] or lines)
