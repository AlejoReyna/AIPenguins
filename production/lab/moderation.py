"""Chat screening for what AI Penguins forbids, without keeping everyone's chat.

Every world chat line (``m#sm``) passes through :func:`classify` before Houdini sees it.
Nothing is written for a clean line. A line that matches a prohibited category is not
shown to the room (online moderators still see it, like Houdini's own filter), and only
that line, plus the earlier lines of the same player that completed the match, is stored
in ``lab_moderation_flag`` for review. Recent lines live only in memory, per player, for
``WINDOW_SECONDS``, so a sentence split over several messages is still caught.

Categories (docs/moderacion.md):
  abuso_infantil  sexual content involving minors
  violacion       rape
  abuso_sexual    sexual abuse, harassment, asking for nudes
  ilicito         offering or buying drugs, weapons, stolen cards, doxxing, hacking

Swearing is allowed and is not a category. The rules are word lists: they catch the
obvious cases and some evasions (accents, leetspeak, repeated or spaced-out letters),
not everything, and they can flag a false positive. A flag is a lead for a human, so
nothing here bans an account. After ``MUTE_AFTER`` flags in one session the player is
muted for the rest of it (their lines then reach moderators only).

Environment: LAB_MODERATION_ENABLED (default on), LAB_MODERATION_RETENTION_DAYS (90).
"""
import collections
import logging
import os
import re
import time
import unicodedata

logger = logging.getLogger('lab.moderation')

CHILD = 'abuso_infantil'
RAPE = 'violacion'
SEXUAL_ABUSE = 'abuso_sexual'
ILLEGAL = 'ilicito'
CATEGORIES = (CHILD, RAPE, SEXUAL_ABUSE, ILLEGAL)

WINDOW_SECONDS = 90.0
WINDOW_LINES = 6
MUTE_AFTER = 3
TEXT_MAX = 300

_LEET = str.maketrans({'0': 'o', '1': 'i', '3': 'e', '4': 'a', '5': 's', '7': 't', '8': 'b',
                       '@': 'a', '$': 's', '!': 'i', '|': 'l', '+': 't'})
_NON_WORD = re.compile(r'[^a-z0-9ñ]+')
_REPEAT = re.compile(r'(.)\1+')


def _fold(text):
    text = unicodedata.normalize('NFKD', str(text).casefold())
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return text


def normalize(text):
    """Accent-free, leetspeak-decoded, repeated letters collapsed, single-spaced words.

    Patterns below are written in the same collapsed form ("folar" for "follar",
    "pero" for "perro"); _REPEAT collapses every run, so they must be too.
    """
    folded = _fold(text)
    folded = re.sub(r'(\d+)(?=(?:anos|yo)\b)', r'\1 ', folded)
    # Digits that stand for letters only inside words ("s3xo"), not ages ("12 años").
    folded = re.sub(r'(?<=[a-z])[0-9@$!|+]+|[0-9@$!|+]+(?=[a-z])',
                    lambda m: m.group(0).translate(_LEET), folded)
    folded = folded.replace('@', 'a').replace('$', 's')
    words = _NON_WORD.sub(' ', folded).split()
    return ' '.join(_REPEAT.sub(r'\1', word) for word in words)


def _squash_spaced(text):
    """Join runs of single letters: "v i o l a r" -> "violar"."""
    return re.sub(r'\b(?:[a-zñ] ){2,}[a-zñ]\b', lambda m: m.group(0).replace(' ', ''), text)


def _rx(pattern):
    return re.compile(pattern)


# Minors: words, and an explicit age under 16 ("tengo 12 años", "de 9 años", "12yo").
_MINOR = _rx(r'\b(?:nin[oa]s?|chiquit[oa]s?|menores|menor(?:es)? de edad|'
             r'escuincl[ea]s?|kids?|child(?:ren)?|minors?|underage|preten\w*|'
             r'(?:[1-9]|1[0-5]) (?:anos|yo|years? old))\b')
# Sexual terms that are not ordinary swearing in Mexican Spanish ("verga", "chingar" are left out).
_SEXUAL = _rx(r'\b(?:sexo|sexual(?:es)?|sexy|desnud[oa]s?|encuerad[oa]s?|sin ropa|nudes?|naked|'
              r'packs?|porno?|pornografia|cogert[ea]|cogerla|cogerlo|coger(?:me|nos)?|folar\w*|'
              r'mamar\w*|chupar(?:la|mela|tela)|penes?|vaginas?|tetas|nalgas|'
              r'excitad[oa]s?|cachond[oa]s?|calenturient[oa]|hacer el amor|tocart[ea]|tocarla|tocarlo|'
              r'manosear\w*|fuck|sex|horny|dick|pusy)\b')
_CHILD_DIRECT = _rx(r'\b(?:pedofil\w*|pederast\w*|pedo bear|lolicon|shotacon|'
                    r'porno infantil|pornografia infantil|child ?porn\w*|cp de (?:nin|menor)\w*|'
                    r'csam|jailbait)\b')
_RAPE = _rx(r'\b(?:viol(?:ar|arte|arla|arlo|arlos|arlas|arte|ada|ado|adas|ados|ador|adores|acion|aciones|'
            r'aron|o|e|en|amos)|rape[sd]?|raping|rapist\w*|estupro)\b')
# "violar las reglas / la ley / tus derechos" is not rape.
_RAPE_EXCUSE = _rx(r'\bviol\w* (?:(?:a|de|del) )?(?:(?:las|la|los|el|tus|sus|mis|nuestr[oa]s|una|un) )?'
                   r'(?:regl\w*|ley\w*|norm\w*|derech\w*|privacidad|seguridad|contrat\w*|acuerd\w*|'
                   r'termin\w*|codig\w*|protocol\w*|semaforo|limite\w*)')
_SEXUAL_ABUSE = _rx(r'\b(?:abuso sexual|abusos sexuales|acoso sexual|abusar de (?:ella|el|ti|ellas|ellos|una|un)|'
                    r'abuse (?:her|him|you)|'
                    r'(?:manda|mandame|pasa|pasame|ensena|ensename|send|show)(?: me)? '
                    r'(?:tu |tus |una |unas |me )?(?:pack|packs|nudes?|fotos? desnud\w*|fotos? sin ropa|'
                    r'fotos? intimas|tetas|nalgas)|'
                    r'sextorsion|grom(?:ing|ear|eo))\b')
_ILLEGAL = _rx(r'\b(?:(?:vendo|vendemos|compro|venta de|se vende|surto)'
               r' (?:coca|cocaina|cristal|crico|meth|metanfetamina|fentanil\w*|fenta|heroina|perico|'
               r'tachas|lsd|piedra|armas?|pistolas?|cuernos? de chivo|rifles?|balas|cartuchos|'
               r'tarjetas? clonadas|cuentas robadas|datos robados)|'
               r'(?:selling|buying) (?:coke|cocaine|meth|fentanyl|heroin|guns?|stolen cards?)|'
               r'tarjetas? clonadas|carding|c dumps?|lavado de dinero|lavar dinero|money laundering|'
               r'(?:te|lo|la|los) (?:voy a|vamos a) (?:secuestrar|doxear|doxxear|swatear)|'
               r'dox(?:ear|eo|ing)|swating|sicariato|contrato un sicario|'
               r'hackear (?:cuentas|correos?|facebook|instagram|whatsapp|bancos?))\b')


def classify(text):
    """Category of one normalized-or-raw line, or None. Pure; no context."""
    return _classify(normalize(text))


def _classify(norm):
    if not norm:
        return None
    for candidate in (norm, _squash_spaced(norm)):
        if _CHILD_DIRECT.search(candidate):
            return CHILD
        if _MINOR.search(candidate) and _SEXUAL.search(candidate):
            return CHILD
        if _RAPE.search(candidate) and not _RAPE_EXCUSE.search(candidate):
            return RAPE
        if _SEXUAL_ABUSE.search(candidate):
            return SEXUAL_ABUSE
        if _ILLEGAL.search(candidate):
            return ILLEGAL
    squashed = norm.replace(' ', '')
    if re.search(r'pedofil|pornoinfantil|pornografiainfantil|childporn', squashed):
        return CHILD
    return None


class Screen:
    """Per-player recent lines (memory only) and the decision for a new line."""

    def __init__(self, window_seconds=WINDOW_SECONDS, window_lines=WINDOW_LINES, clock=time.monotonic):
        self.window_seconds = float(window_seconds)
        self.window_lines = int(window_lines)
        self.clock = clock
        self._recent = {}

    def check(self, player_id, text):
        """Return (category, evidence_lines) or (None, ()). Evidence is only kept on a hit."""
        now = self.clock()
        recent = self._recent.get(player_id)
        if recent is None:
            recent = self._recent[player_id] = collections.deque(maxlen=self.window_lines)
        while recent and now - recent[0][0] > self.window_seconds:
            recent.popleft()
        line = str(text)[:TEXT_MAX]
        norm = normalize(line)
        category = _classify(norm)
        if category is not None:
            recent.clear()
            return category, (line,)
        if recent:
            joined = ' '.join([n for _, _, n in recent] + [norm])
            category = _classify(joined)
            if category is not None:
                evidence = tuple(raw for _, raw, _ in recent) + (line,)
                recent.clear()
                return category, evidence
        recent.append((now, line, norm))
        return None, ()

    def forget(self, player_id):
        self._recent.pop(player_id, None)


CREATE_SQL = (
    'CREATE TABLE IF NOT EXISTS lab_moderation_flag ('
    ' id bigserial PRIMARY KEY,'
    ' created_at timestamptz NOT NULL DEFAULT now(),'
    ' penguin_id integer NOT NULL,'
    ' username varchar(12) NOT NULL,'
    ' room_id integer,'
    ' category varchar(24) NOT NULL,'
    ' message text NOT NULL,'
    ' reviewed boolean NOT NULL DEFAULT false'
    ')'
)
INDEX_SQL = 'CREATE INDEX IF NOT EXISTS lab_moderation_flag_created ON lab_moderation_flag (created_at)'
INSERT_SQL = ('INSERT INTO lab_moderation_flag (penguin_id, username, room_id, category, message) '
              'VALUES (:penguin_id, :username, :room_id, :category, :message)')
PRUNE_SQL = "DELETE FROM lab_moderation_flag WHERE created_at < now() - make_interval(days => :days)"


class FlagStore:
    """Postgres sink for flagged lines only. Creates its table on first use."""

    def __init__(self, db, retention_days=90):
        self.db = db
        self.retention_days = int(retention_days)
        self._ready = False

    async def _ensure(self):
        if self._ready:
            return
        await self.db.status(self.db.text(CREATE_SQL))
        await self.db.status(self.db.text(INDEX_SQL))
        if self.retention_days > 0:
            await self.db.status(self.db.text(PRUNE_SQL).bindparams(days=self.retention_days))
        self._ready = True

    async def add(self, penguin_id, username, room_id, category, lines):
        await self._ensure()
        await self.db.status(self.db.text(INSERT_SQL).bindparams(
            penguin_id=int(penguin_id), username=str(username)[:12],
            room_id=int(room_id) if room_id is not None else None,
            category=category, message='\n'.join(lines)[:TEXT_MAX * WINDOW_LINES]))


class ModerationBridge:
    def __init__(self, store, screen=None, mute_after=MUTE_AFTER):
        self.store = store
        self.screen = screen or Screen()
        self.mute_after = int(mute_after)
        self.strikes = collections.Counter()

    async def screen_chat(self, p, message):
        """True when the line was stopped and must not reach the room."""
        if getattr(p, 'muted', False):
            return False
        category, evidence = self.screen.check(p.id, message)
        if category is None:
            return False
        room = getattr(p, 'room', None)
        room_id = getattr(room, 'id', None)
        try:
            await self.store.add(p.id, getattr(p, 'username', ''), room_id, category, evidence)
        except Exception:
            logger.exception('Could not store a moderation flag')
        logger.warning('Chat flagged: penguin=%s category=%s', p.id, category)
        if room is not None:
            try:
                await room.send_xt('mm', message, p.id, f=lambda px: px.moderator)
            except Exception:
                pass
        self.strikes[p.id] += 1
        if self.mute_after and self.strikes[p.id] >= self.mute_after:
            p.muted = True
        return True


def enabled():
    return os.environ.get('LAB_MODERATION_ENABLED', '1').lower() not in ('0', 'false', 'no', 'off')


def hook_chat_handler():
    """Wrap Houdini's ``m#sm`` callback so screening runs before /party, bots and broadcast."""
    import functools

    from houdini.handlers.play import message as message_module

    listener = message_module.handle_send_message
    original = listener.callback
    if getattr(original, '_lab_moderation_hook', False):
        return

    @functools.wraps(original)
    async def handle_send_message(p, penguin_id: int, message: str):
        bridge = getattr(p.server, 'lab_moderation', None)
        if bridge is not None and penguin_id == p.id:
            if await bridge.screen_chat(p, message):
                return
        return await original(p, penguin_id, message)

    handle_send_message._lab_moderation_hook = True
    listener.callback = handle_send_message


def install():
    """Call after the other world hooks so this wrapper runs first."""
    if not enabled():
        return
    from houdini.houdini import Houdini

    original_init = Houdini.__init__

    def initialize(self, config):
        original_init(self, config)
        if config.type == 'world':
            from houdini.data import db
            retention = int(os.environ.get('LAB_MODERATION_RETENTION_DAYS', '90') or 0)
            self.lab_moderation = ModerationBridge(FlagStore(db, retention_days=retention))
            hook_chat_handler()

    Houdini.__init__ = initialize

