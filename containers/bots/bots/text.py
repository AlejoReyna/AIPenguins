"""Message sanitation and mention matching.

Piece of care: everything a bot says goes through the same XT line as player
chat, ``%xt%s%m#sm%-1%<id>%<message>%``. Houdini also treats messages that
start with a command prefix as server commands. Generated text must never be
able to break framing or inject protocol data.
"""
import re
import unicodedata

# Delimiters of the wire protocol and separators of the compiled player
# string (id|nickname|...). A generated message must not contain them.
_FORBIDDEN_CHARS = '%|\x00'
_COMMAND_PREFIXES = '!?.'
_WHITESPACE_RE = re.compile(r'\s+')
# Printable subset check: allow anything except control characters and DEL.
_NONPRINT_RE = re.compile(r'[\x00-\x1f\x7f\x9f]+')


def fold(value):
    """Case/accent-insensitive matching without treating text as instructions."""
    return ''.join(c for c in unicodedata.normalize('NFKD', str(value).casefold())
                   if not unicodedata.combining(c))


def sanitize(text, max_length=54):
    """Return a chat-safe string or '' when nothing meaningful survives.

    - removes protocol delimiters (% | NUL) instead of escaping them, so no
      extra field can ever be parsed out of the payload;
    - replaces control characters with spaces;
    - drops leading command prefixes so replies cannot invoke Houdini
      commands (! ? .);
    - collapses whitespace and truncates to the AS2 chat box length.
    """
    if not isinstance(text, str):
        text = str(text)
    cleaned = ''.join(' ' if unicodedata.category(c).startswith('C') else c for c in text)
    cleaned = cleaned.translate({ord(c): None for c in _FORBIDDEN_CHARS})
    # A reply must not start with a word lookalike of a command prefix.
    cleaned = cleaned.lstrip()
    while cleaned and cleaned[0] in _COMMAND_PREFIXES:
        cleaned = cleaned[1:].lstrip()
    cleaned = _WHITESPACE_RE.sub(' ', cleaned).strip()
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].strip()
    return cleaned


# Words that leave a shortened line hanging ("... como la").
_DANGLING = frozenset('a al and at by como con de del e el en for from in la las lo los mi my o of on or para por '
                      'que se sin su the to tu tus un una unas unos with y your cuando hacia hasta muy desde entre'.split())


def shorten(text, max_length=54):
    """``sanitize`` for model text: a long line ends at a sentence, a clause or a word, never inside one."""
    whole = sanitize(text, max(len(str(text)), max_length))
    if len(whole) <= max_length:
        return whole
    head = whole[:max_length + 1]
    for pattern in (r'[.!?\u2026]+(?=\s)', r'[,;:](?=\s)'):
        ends = [match.end() for match in re.finditer(pattern, head) if match.end() <= max_length]
        if ends and ends[-1] >= max_length // 2:
            return head[:ends[-1]].rstrip(' ,;:')
    words = head.split(' ')[:-1]
    while len(words) > 1 and fold(words[-1]).strip('\u00a1\u00bf,;:') in _DANGLING:
        words.pop()
    return ' '.join(words).rstrip(' ,;:\u00a1\u00bf') or whole[:max_length].strip()


def mentions(message, names):
    """True when any of ``names`` (case-insensitive) appears in the message."""
    if not message:
        return False
    lowered = fold(message)
    return any(name and re.search(r'(?<!\w)' + re.escape(fold(name)) + r'(?!\w)', lowered)
               for name in names)


_LEADING_FILLER = re.compile(r'^(?:oye|hey|ey|hola|porfa)(?!\w)[\s,:;!¡.]*', re.IGNORECASE)


def strip_mention(message, names):
    """Remove the bot's own names so «Cadence, pon despacito» reads «pon despacito».

    Used only to hand the speaker's words to the music parser (which expects the
    order itself); greetings in front of the name («oye Cadence, ...») go too.
    """
    text = str(message or '')
    for name in sorted({n for n in names if n}, key=len, reverse=True):
        text = re.sub(r'(?<!\w)' + re.escape(name) + r'(?!\w)', ' ', text, flags=re.IGNORECASE)
    text = ' '.join(text.split()).strip(' ,:;!¡¿.')
    previous = None
    while previous != text:
        previous = text
        text = _LEADING_FILLER.sub('', text).strip(' ,:;!¡¿.')
    return text
