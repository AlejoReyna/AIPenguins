"""Numbers a penguin may say: only those it was given this turn.

The prompt asks the model to admit what it does not know. This is the check that does
not depend on the model: a price, a time or a larger number that appears nowhere in the
data it received was made up. Words without numbers («tengo descafeinado») are not covered.
"""
import re

from . import text

_MONEY = r'(?:monedas?|pesos?|dolar(?:es)?|coins?|dollars?|bucks?)'
_NUMBER_WORDS = (r'(?:dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez|once|doce|quince|veinte|treinta|cuarenta'
                 r'|cincuenta|cien|ciento|doscientas?|quinientas?|mil|two|three|four|five|six|seven|eight|nine|ten'
                 r'|twenty|thirty|fifty|hundred|thousand)')
_ISO_DATE_RE = re.compile(r'\b\d{4}-\d{2}-\d{2}t?')
_OFFSET_RE = re.compile(r'(?<=:\d{2})[+-]\d{2}:\d{2}\b')
_CLOCK_RE = re.compile(r'(?<!\d)(\d{1,2}):(\d{2})(?!\d)')
_HOUR_RE = re.compile(r'\b(?:a las?|at|son las?) (\d{1,2})\b(?!:)|\b(\d{1,2}) ?(?:am|pm|hrs?|horas?)\b')
_PRICE_RE = re.compile(r'\$ ?(\d+)|\b(\d+) ' + _MONEY + r'\b')
_SPELLED_PRICE_RE = re.compile(r'\b' + _NUMBER_WORDS + ' ' + _MONEY + r'\b')
_LARGE_RE = re.compile(r'(?<![\d:])\d{2,}(?![\d:])')

_HOURS = {word: str(value) for value, word in enumerate(
    'una dos tres cuatro cinco seis siete ocho nueve diez once doce'.split(), 1)}
_SPELLED_HOUR_RE = re.compile(r'\ba las? (' + '|'.join(_HOURS) + r')\b')

UNKNOWN = ('Ese dato no lo se, mejor preguntame otra cosa.', 'Uy, eso no lo se. No te quiero inventar.',
           'No tengo ese dato, pero aqui sigo si quieres platicar.')
UNKNOWN_EN = ("I don't know that one, ask me something else.", "Not sure about that, I won't make it up.")
_ENGLISH_RE = re.compile(r'\b(?:the|what|when|where|how|is|are|do|does|you|much|many)\b')


def _known(evidence):
    """(clock times, numbers). An ISO date is no price and no opening hour, so it does not count here."""
    evidence = _ISO_DATE_RE.sub(' ', _OFFSET_RE.sub(' ', evidence))
    clocks, numbers = set(), set(re.findall(r'\d+', evidence))
    for hour, minute in _CLOCK_RE.findall(evidence):
        for value in {int(hour), int(hour) % 12 or 12}:  # 20:00 is also «las 8»
            clocks.add((value, int(minute)))
            if minute == '00':
                numbers.add(str(value))
    return clocks, numbers


def unsupported_number(line, evidence):
    """True when ``line`` states a time, price or number of two digits or more missing from ``evidence``."""
    line, evidence = text.fold(line), text.fold(evidence)
    clocks, numbers = _known(evidence)
    if any((int(h), int(m)) not in clocks for h, m in _CLOCK_RE.findall(line)):
        return True
    if any(price not in evidence for price in _SPELLED_PRICE_RE.findall(line)):
        return True
    if any(str(int(a or b)) not in numbers for pattern in (_HOUR_RE, _PRICE_RE) for a, b in pattern.findall(line)):
        return True
    if any(_HOURS[word] not in numbers for word in _SPELLED_HOUR_RE.findall(line)):
        return True
    anywhere = set(re.findall(r'\d+', evidence))  # «hoy es 22» may quote the date
    return any(value not in anywhere for value in _LARGE_RE.findall(line))


def unknown_line(message, rng):
    folded = text.fold(message)
    return rng.choice(UNKNOWN_EN if len(_ENGLISH_RE.findall(folded)) >= 2 else UNKNOWN)
