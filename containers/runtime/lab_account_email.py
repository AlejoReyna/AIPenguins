"""Penguin e-mail: add and confirm an address, and recover a forgotten password with it.

Routes (nginx publishes /account/ and limits it per connection):
  POST /account/recover        name, email            -> mails a reset link; the answer never tells if they match
  POST /account/reset          token, password        -> changes the password, once
  POST /account/email          name, password, email  -> mails a confirmation link to that address
  POST /account/email/confirm  token                  -> stores the address

An address reaches the database only after its owner opens the link, so a typo cannot hand the
penguin to a stranger. Links carry the token after '#', which browsers never send to a server.
Redis keeps only the token's SHA-256, with a TTL, plus a fingerprint of the password in force:
any password change voids every link sent before it.

Mail goes out through Amazon SES (SMTP over TLS). Without these variables, which come from the
hand-made Secret `ses-smtp`, the routes answer 503 and signup works as before:
  LAB_SMTP_HOST, LAB_SMTP_USER, LAB_SMTP_PASSWORD
Optional: LAB_SMTP_PORT (465), LAB_MAIL_FROM (no-reply@ the host of PLAY_URL),
LAB_MAIL_MAX_PER_DAY (200, for the whole site). LAB_SMTP_TLS=off is for tests on loopback.

Neither addresses nor tokens are ever logged.
"""
import asyncio
import hashlib
import hmac
import html
import ipaddress
import json
import logging
import os
import re
import secrets
import smtplib
import ssl
import time
from email.message import EmailMessage
from urllib.parse import urlsplit

import lab_signup_limit

HOUR = 3600
DAY = 24 * HOUR
RESET_TTL = HOUR
CONFIRM_TTL = DAY
MAX_PENGUINS_PER_EMAIL = 5
PREFIX = 'lab:account:'

EMAIL_RE = re.compile(r"[a-z0-9._%+'-]{1,64}@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}")
# Bots and old test accounts carry made-up addresses; mailing them would only cause bounces.
UNDELIVERABLE = re.compile(r'(?:^|\.)(?:example\.(?:com|net|org)|example|invalid|test|local|localhost|lan|internal)$')

UNAVAILABLE = 'El correo todavía no está disponible. Inténtalo más tarde.'
TOO_MANY = 'Demasiados intentos. Espera una hora y vuelve a probar.'
BAD_EMAIL = 'Escribe un correo válido.'
BAD_LOGIN = 'El nombre o la contraseña no son correctos.'
BAD_LINK = 'Este enlace ya se usó o caducó. Pide uno nuevo.'
BAD_PASSWORD = 'La contraseña debe tener entre 8 y 128 caracteres.'
EMAIL_FULL = 'Ese correo ya tiene demasiados pingüinos. Usa otro.'

logger = logging.getLogger('lab.account_email')


class Refused(Exception):
    """An answer for the player: a message safe to show and an HTTP status."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def clean_email(raw):
    """Normalized deliverable address, or None."""
    email = str(raw or '').strip().lower()
    if len(email) > 254 or not EMAIL_RE.fullmatch(email) or '..' in email:
        return None
    return None if UNDELIVERABLE.search(email.rsplit('@', 1)[1]) else email


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def keyed(value):
    """Redis key part for a name, address or connection, unreadable without the server's secret."""
    return hmac.new(lab_signup_limit._secret(), value.encode('utf-8'), hashlib.sha256).hexdigest()[:32]


class Mailer:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.host = env.get('LAB_SMTP_HOST', '')
        self.user = env.get('LAB_SMTP_USER', '')
        self.password = env.get('LAB_SMTP_PASSWORD', '')
        self.port = int(env.get('LAB_SMTP_PORT') or 465)
        self.site = env.get('PLAY_URL', 'http://localhost').rstrip('/')
        self.sender = env.get('LAB_MAIL_FROM') or f'AI Penguins <no-reply@{urlsplit(self.site).hostname}>'
        self.max_per_day = int(env.get('LAB_MAIL_MAX_PER_DAY') or 200)
        self.tls = env.get('LAB_SMTP_TLS', 'on') != 'off'
        if not self.tls and not self._loopback():
            raise ValueError('LAB_SMTP_TLS=off is only allowed on a loopback address')

    def _loopback(self):
        try:
            return ipaddress.ip_address(self.host).is_loopback
        except ValueError:
            return False

    @property
    def enabled(self):
        return bool(self.host and self.user and self.password)

    def message(self, to, subject, lines, button=None):
        """Plain text and HTML versions of the same short message. ``button`` is (label, url)."""
        msg = EmailMessage()
        msg['From'], msg['To'], msg['Subject'] = self.sender, to, subject
        text = list(lines[:1]) + ([f'{button[0]}: {button[1]}'] if button else []) + list(lines[1:])
        msg.set_content('\n\n'.join(text) + '\n\nAI Penguins\n')
        paragraphs = [f'<p style="margin:0 0 18px">{html.escape(line)}</p>' for line in lines]
        if button:
            paragraphs.insert(1, f'<p style="margin:0 0 18px"><a href="{html.escape(button[1])}" style="display:inline-block;'
                                 'padding:14px 26px;border-radius:16px;background:#2b6ec1;color:#ffffff;font-weight:bold;'
                                 f'text-decoration:none">{html.escape(button[0])}</a></p>')
        msg.add_alternative('<!doctype html><html lang="es"><body style="margin:0;padding:28px 22px;background:#ffffff;'
                            'color:#0d1f3a;font:17px/1.5 Arial,Helvetica,sans-serif">' + ''.join(paragraphs)
                            + '<p style="margin:0">AI Penguins</p></body></html>', subtype='html')
        return msg

    def send(self, msg):
        if self.tls:
            connection = smtplib.SMTP_SSL(self.host, self.port, timeout=15, context=ssl.create_default_context())
        else:
            connection = smtplib.SMTP(self.host, self.port, timeout=15)
        with connection:
            connection.login(self.user, self.password)
            connection.send_message(msg)


class AccountEmail:
    """The rules, apart from Sanic and the database so they can be tested on their own.

    ``accounts`` reads and writes penguins, ``passwords`` hashes them like the game does, and
    ``spawn`` runs a coroutine after answering.
    """

    def __init__(self, accounts, passwords, redis, mailer, spawn):
        self.accounts, self.passwords, self.redis = accounts, passwords, redis
        self.mailer, self.spawn = mailer, spawn

    # Limits and links

    async def _hit(self, name, limit, seconds):
        """Count one use; False once the limit for the window is spent."""
        key = PREFIX + name
        await self.redis.set(key, 0, ex=seconds, nx=True)  # with its TTL first; INCR keeps it
        return await self.redis.incr(key) <= limit

    async def _spent(self, name, limit):
        return int(await self.redis.get(PREFIX + name) or 0) >= limit

    async def _guard(self, connection):
        if not self.mailer.enabled:
            raise Refused(UNAVAILABLE, 503)
        if connection and not await self._hit('ip:' + keyed(connection), 20, HOUR):
            raise Refused(TOO_MANY, 429)

    async def _link(self, kind, page, penguin, email, ttl):
        token = secrets.token_urlsafe(32)
        value = json.dumps({'id': penguin.id, 'email': email, 'password': digest(penguin.password)})
        await self.redis.set(f'{PREFIX}{kind}:{digest(token)}', value, ex=ttl)
        return f'{self.mailer.site}/{page}#t={token}'

    async def _redeem(self, kind, token):
        """Spend a link and return (penguin, address); refuse it if the password changed since."""
        raw = await self.redis.getdel(f'{PREFIX}{kind}:{digest(str(token or ""))}')
        data = json.loads(raw) if raw else None
        penguin = await self.accounts.by_id(data['id']) if data else None
        if penguin is None or digest(penguin.password) != data['password']:
            raise Refused(BAD_LINK)
        return penguin, data['email']

    async def _mail(self, to, *content):
        if not await self._hit('mail:' + time.strftime('%Y-%m-%d', time.gmtime()), self.mailer.max_per_day, 2 * DAY):
            logger.error('Daily mail limit reached; message not sent')
            return
        msg = self.mailer.message(to, *content)
        for attempt in (1, 2):
            try:
                await asyncio.get_running_loop().run_in_executor(None, self.mailer.send, msg)
                logger.info('Message accepted by the mail server')
                return
            except (OSError, smtplib.SMTPException) as exc:  # the text may carry the address
                logger.warning('Mail attempt %d failed: %s', attempt, type(exc).__name__)

    async def _quietly(self, work):
        """Background work: a failure is logged by type and never reaches the player."""
        try:
            await work
        except Exception as exc:
            logger.error('Account mail failed: %s', type(exc).__name__)

    # Password recovery

    async def recover(self, name, email, connection=None):
        await self._guard(connection)
        email = clean_email(email)
        if not email:
            raise Refused(BAD_EMAIL)
        # After answering: neither the reply nor its timing tells whether the pair exists.
        self.spawn(self._quietly(self._send_reset(str(name or '').strip().lower(), email)))

    async def _send_reset(self, name, email):
        penguin = await self.accounts.by_name(name)
        if penguin is None or clean_email(penguin.email) != email:
            return
        if not await self._hit(f'reset-sent:{penguin.id}', 3, HOUR):
            return
        link = await self._link('reset', 'recuperar.html', penguin, email, RESET_TTL)
        await self._mail(email, 'Recupera tu contraseña de AI Penguins', [
            f'Hola, {penguin.username.title()}. Pediste cambiar la contraseña de tu pingüino.',
            'El enlace sirve una sola vez y caduca en una hora.',
            'Si no fuiste tú, ignora este mensaje: tu contraseña sigue igual.',
        ], ('Elegir una contraseña nueva', link))

    async def reset(self, token, password, connection=None):
        await self._guard(connection)
        password = str(password or '')
        if not 8 <= len(password) <= 128:
            raise Refused(BAD_PASSWORD)
        penguin, email = await self._redeem('reset', token)
        # The address may have changed after the link was sent.
        if clean_email(penguin.email) != email:
            raise Refused(BAD_LINK)
        if not await self.accounts.set_password(penguin, await self.passwords.hash(password)):
            raise Refused(BAD_LINK)
        # Drop the login in progress, if any, and the failed attempts that led here.
        await self.redis.delete(*(f'{penguin.username}.{key}' for key in ('lkey', 'ckey', 'flood')))
        return penguin.username.title()

    # Adding or changing the address

    async def request_email(self, name, password, email, connection=None):
        await self._guard(connection)
        email = clean_email(email)
        if not email:
            raise Refused(BAD_EMAIL)
        name = str(name or '').strip().lower()
        failures = 'login-failed:' + keyed(name)
        if await self._spent(failures, 5):
            raise Refused(TOO_MANY, 429)
        penguin = await self.accounts.by_name(name)
        if not await self.passwords.check(str(password or ''), penguin.password if penguin else None):
            await self._hit(failures, 5, HOUR)
            raise Refused(BAD_LOGIN)
        self.spawn(self._quietly(self._send_confirmation(penguin, email)))

    async def after_signup(self, penguin, email):
        """Called by the signup route with whatever the form sent; it must never break a signup."""
        email = clean_email(email)
        if email and self.mailer.enabled:
            self.spawn(self._quietly(self._send_confirmation(penguin, email)))

    async def _send_confirmation(self, penguin, email):
        # Nobody can use the form to flood a mailbox that is not theirs.
        if not (await self._hit(f'confirm-sent:{penguin.id}', 3, HOUR)
                and await self._hit('confirm-to:' + keyed(email), 3, DAY)):
            return
        link = await self._link('confirm', 'correo.html', penguin, email, CONFIRM_TTL)
        await self._mail(email, 'Confirma tu correo de AI Penguins', [
            f'Hola, {penguin.username.title()}. Confirma este correo para poder recuperar tu contraseña si la olvidas.',
            'El enlace caduca en 24 horas.',
            'Si no tienes un pingüino con ese nombre, ignora este mensaje: no guardaremos tu correo.',
        ], ('Confirmar mi correo', link))

    async def confirm_email(self, token, connection=None):
        await self._guard(connection)
        penguin, email = await self._redeem('confirm', token)
        if await self.accounts.others_with_email(penguin, email) >= MAX_PENGUINS_PER_EMAIL:
            raise Refused(EMAIL_FULL)
        previous = clean_email(penguin.email)
        if not await self.accounts.set_email(penguin, email):
            raise Refused(BAD_LINK)
        if previous and previous != email:
            self.spawn(self._quietly(self._mail(previous, 'Cambió el correo de tu pingüino', [
                f'Hola, {penguin.username.title()}. Tu pingüino ahora usa otro correo para recuperar la contraseña.',
                'Si no fuiste tú, alguien más conoce tu contraseña de AI Penguins.',
            ])))
        return penguin.username.title()


class GinoAccounts:
    """Penguins in PostgreSQL. Writes require the password in force to be the one that was checked."""

    def __init__(self, db, penguin):
        self.db, self.penguin = db, penguin

    async def by_name(self, name):
        return await self.penguin.query.where(self.db.func.lower(self.penguin.username) == name).gino.first()

    async def by_id(self, penguin_id):
        return await self.penguin.get(penguin_id)

    async def others_with_email(self, penguin, email):
        return await self.db.select([self.db.func.count(self.penguin.id)]).where(
            (self.db.func.lower(self.penguin.email) == email) & (self.penguin.id != penguin.id)).gino.scalar()

    async def _update(self, penguin, **values):
        changed = await self.penguin.update.values(**values).where(
            (self.penguin.id == penguin.id) & (self.penguin.password == penguin.password)
        ).returning(self.penguin.id).gino.scalar()
        return changed is not None

    async def set_password(self, penguin, password):
        return await self._update(penguin, password=password)

    async def set_email(self, penguin, email):
        return await self._update(penguin, email=email)


class GamePasswords:
    """The same hash as signup (dash.routes.create.legacy), off the event loop: bcrypt is slow."""

    def __init__(self, crypto, bcrypt, static_key):
        self.crypto, self.bcrypt, self.static_key = crypto, bcrypt, static_key
        self.nobody = bcrypt.hashpw(secrets.token_bytes(16), bcrypt.gensalt(12)).decode('utf-8')

    def _login_hash(self, password):
        return self.crypto.get_login_hash(self.crypto.hash(password).upper(), rndk=self.static_key).encode('utf-8')

    async def hash(self, password):
        work = lambda: self.bcrypt.hashpw(self._login_hash(password), self.bcrypt.gensalt(12)).decode('utf-8')  # noqa: E731
        return await asyncio.get_running_loop().run_in_executor(None, work)

    async def check(self, password, stored):
        """An unknown penguin (stored=None) costs the same time as a wrong password."""
        work = lambda: self.bcrypt.checkpw(self._login_hash(password), (stored or self.nobody).encode('utf-8'))  # noqa: E731
        return await asyncio.get_running_loop().run_in_executor(None, work) and stored is not None


service = None


async def after_signup(penguin, email):
    if service is not None:
        try:
            await service.after_signup(penguin, email)
        except Exception as exc:
            logger.error('Signup mail failed: %s', type(exc).__name__)


def install():
    """Add the routes to dash's Sanic app. run.py calls it before dash starts."""
    import bcrypt
    from sanic import Blueprint, response

    from dash import app
    from dash.crypto import Crypto
    from dash.data import db
    from dash.data.penguin import Penguin

    blueprint = Blueprint('lab_account', url_prefix='/account')
    mailer = Mailer()

    @app.listener('after_server_start')
    async def start(sanic, _loop):
        global service
        service = AccountEmail(GinoAccounts(db, Penguin), GamePasswords(Crypto, bcrypt, app.config.STATIC_KEY),
                               sanic.ctx.redis, mailer, sanic.add_task)
        logger.info('Account mail is %s', 'on' if mailer.enabled else 'off (no SMTP credentials)')

    def route(path, method, *fields):
        async def handler(request):
            values = [request.form.get(field, '') for field in fields]
            try:
                name = await getattr(service, method)(*values, connection=lab_signup_limit.client_bucket(request))
            except Refused as refusal:
                return response.json({'error': str(refusal)}, status=refusal.status)
            except Exception as exc:
                logger.error('%s failed: %s', method, type(exc).__name__)
                return response.json({'error': UNAVAILABLE}, status=503)
            return response.json({'ok': True, **({'name': name} if name else {})})
        blueprint.add_route(handler, path, methods=['POST'], name=method)

    route('/recover', 'recover', 'name', 'email')
    route('/reset', 'reset', 'token', 'password')
    route('/email', 'request_email', 'name', 'password', 'email')
    route('/email/confirm', 'confirm_email', 'token')
    app.blueprint(blueprint)
