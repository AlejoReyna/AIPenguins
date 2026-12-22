"""Orders at a counter: «quiero una pizza de queso» is answered by whoever serves there.

Unnamed chat is normally answered by chance (``other_chance``), so a player who
orders without naming the waitress was ignored most of the time. A line that
reads as an order, said in a room where a server works, always reaches that
server; the server is told to take it in character. Orders exist only as
dialogue: no item is given, no coins move.
"""
import re

from . import text

# Matched on folded text (lowercase, no accents). An order is a request verb with
# something to eat or drink («quiero una pizza»), a counted item («una de queso
# y un refresco»), or an explicit order phrase («quisiera ordenar»).
_FOOD = (r'pizzas?|rebanadas?|pepperoni|peperoni|hawaianas?|margaritas?|calzones?|pastas?|ensaladas?'
         r'|postres?|pasteles?|helados?|galletas?|cafes?|chocolates?|refrescos?|sodas?|jugos?|aguas?'
         r'|malteadas?|licuados?|smoothies?|bebidas?|tes|combos?|la especial|el menu|algo de (?:comer|tomar)'
         r'|coffee|drinks?|cocoa|soda|slices?|cake|dessert|something to (?:eat|drink)')
_REQUEST = (r'quiero|quisiera|queremos|quisieramos|dame|danos|deme|traeme|traenos|sirveme|ponme'
            r'|me (?:das|da|dan|traes|trae|traen|pones|pone|sirves|sirve|preparas|prepara|haces|hace)'
            r'|nos (?:das|da|traes|trae|sirves|sirve)|pido|pedimos|para mi|para llevar|porfa|por favor'
            r'|i(?:\'d| would) like|i want|can i (?:get|have)|could i (?:get|have)|i\'?ll have|please')
_COUNT = r'una|un|dos|tres|otra|otro|one|two|a|another'
_ORDER_RE = re.compile(
    r'\b(?:' + _REQUEST + r')\b.*\b(?:' + _FOOD + r')\b'
    r'|\b(?:' + _COUNT + r') (?:(?:' + _FOOD + r')\b|de (?:queso|pepperoni|peperoni|chocolate|pescado|jamon|champinones))'
    r'|\b(?:ordenar|ordeno|encargar|hacer (?:un|mi) pedido|mi (?:orden|pedido)|tomar (?:mi|la) orden'
    r'|tomas mi orden|to order|my order|take my order)\b')


def places_order(message):
    """True when a player's line reads as ordering food or drink."""
    return bool(message) and bool(_ORDER_RE.search(text.fold(message)))


def takes_orders(bot):
    """A penguin whose job is serving: «pedidos» among its topics or in its post personality."""
    card = getattr(bot, 'card', None)
    if card is not None and any(text.fold(topic).startswith('pedido') for topic in card.topics):
        return True
    return 'pedidos' in text.fold(getattr(bot, 'personality', None) or '')


def is_waiter(bot):
    """A server whose ficha is about taking orders (the mesera), preferred over the cook."""
    card = getattr(bot, 'card', None)
    return bool(card is not None and any(text.fold(topic).startswith('pedido') for topic in card.topics))


ORDER_INSTRUCTION = ('El jugador te esta haciendo un pedido. Tomalo en tu personaje: confirma en una '
                     'frase corta lo que pidio y dile que ya sale. Si no dijo cual quiere, preguntale; no lo elijas tu. '
                     'No cobres, no des precios ni objetos.')
