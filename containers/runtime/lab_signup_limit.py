"""Per-connection signup limit for dash's legacy create route.

nginx overwrites ``X-Lab-Client-IP`` with Cloudflare's ``CF-Connecting-IP`` (or its own
peer address on the LAN), so the header a browser sends never reaches dash. The address
itself is never stored: Redis keeps an HMAC of it, with a TTL equal to the window, and the
key disappears on its own. IPv6 clients are bucketed by /64, the block one home or phone
gets, so rotating the interface id does not reset the count.

Only public addresses are limited. Private, loopback and link-local ones (the LAN, the
cluster, CI and the bot provisioning scripts, which register many accounts from one host)
are not: through the tunnel every player arrives with a public CF-Connecting-IP.

Limits come from the environment (0 turns the limit off):
  LAB_SIGNUP_MAX_PER_IP        accounts per connection per window (default 1)
  LAB_SIGNUP_IP_WINDOW_HOURS   window length in hours (default 24)
  LAB_SIGNUP_IP_SECRET         HMAC key (defaults to POSTGRES_PASSWORD)

A Redis failure lets the signup through: a broken limiter must not close registration.
"""
import hashlib
import hmac
import ipaddress
import logging
import os

CLIENT_IP_HEADER = 'x-lab-client-ip'
KEY_PREFIX = 'lab:signup-ip:'
LIMIT_MESSAGE = ('Ya se creó una cuenta desde esta conexión hace poco. '
                 'Intenta de nuevo más tarde.')

logger = logging.getLogger('lab.signup_limit')


def _int_env(name, default):
    try:
        return max(0, int(os.environ.get(name, default)))
    except ValueError:
        return default


def max_per_ip():
    return _int_env('LAB_SIGNUP_MAX_PER_IP', 1)


def window_seconds():
    return _int_env('LAB_SIGNUP_IP_WINDOW_HOURS', 24) * 3600


def _secret():
    value = os.environ.get('LAB_SIGNUP_IP_SECRET') or os.environ.get('POSTGRES_PASSWORD') or ''
    return value.encode('utf-8')


def bucket(raw):
    """Normalized bucket of a public address; None for non-public or non-addresses."""
    try:
        address = ipaddress.ip_address(str(raw).strip())
    except ValueError:
        return None
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if not address.is_global:
        return None
    if address.version == 6:
        return str(ipaddress.ip_network(f'{address}/64', strict=False))
    return str(address)


def client_bucket(request):
    header = request.headers.get(CLIENT_IP_HEADER, '')
    return bucket(header.split(',')[0]) or bucket(getattr(request, 'ip', '') or '')


def key_for(address_bucket, secret=None):
    digest = hmac.new(_secret() if secret is None else secret,
                      address_bucket.encode('utf-8'), hashlib.sha256).hexdigest()
    return KEY_PREFIX + digest[:32]


async def check(redis, request):
    """Return the Redis key to record on success, None when unlimited, or False when over."""
    limit = max_per_ip()
    if limit <= 0 or window_seconds() <= 0:
        return None
    address_bucket = client_bucket(request)
    if address_bucket is None:
        return None
    key = key_for(address_bucket)
    try:
        used = await redis.get(key)
    except Exception:
        logger.warning('Signup limit unavailable; allowing signup')
        return None
    if used is not None and int(used) >= limit:
        return False
    return key


async def record(redis, key):
    if not key:
        return
    try:
        # Create the key with its TTL first; INCR keeps an existing TTL.
        await redis.set(key, 0, ex=window_seconds(), nx=True)
        await redis.incr(key)
    except Exception:
        logger.warning('Could not record signup for the per-IP limit')
