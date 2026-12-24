"""Password recovery by e-mail (containers/runtime/lab_account_email.py), without dash or a network."""
import asyncio
import json
import re
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

RUNTIME = Path(__file__).resolve().parents[1] / 'containers/runtime'
sys.path.insert(0, str(RUNTIME))
import lab_account_email as mail  # noqa: E402

ENV = {'LAB_SMTP_HOST': 'smtp.invalid', 'LAB_SMTP_USER': 'user', 'LAB_SMTP_PASSWORD': 'secret', 'PLAY_URL': 'https://aipenguins.xyz'}
ADDRESS = 'ana@correo.mx'


class Redis:
    def __init__(self):
        self.data, self.ttl = {}, {}

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key], self.ttl[key] = str(value).encode(), ex
        return True

    async def get(self, key):
        return self.data.get(key)

    async def getdel(self, key):
        return self.data.pop(key, None)

    async def incr(self, key):
        self.data[key] = str(int(self.data.get(key, 0)) + 1).encode()
        return int(self.data[key])

    async def delete(self, *keys):
        for key in keys:
            self.data.pop(key, None)


class Accounts:
    def __init__(self, *penguins):
        self.penguins = {p.id: p for p in penguins}

    async def by_name(self, name):
        found = next((p for p in self.penguins.values() if p.username == name), None)
        return found and types.SimpleNamespace(**vars(found))

    async def by_id(self, penguin_id):
        return types.SimpleNamespace(**vars(self.penguins[penguin_id]))

    async def others_with_email(self, penguin, email):
        return sum(p.email == email and p.id != penguin.id for p in self.penguins.values())

    async def set_password(self, penguin, password):
        if self.penguins[penguin.id].password != penguin.password:
            return False
        self.penguins[penguin.id].password = password
        return True

    async def set_email(self, penguin, email):
        self.penguins[penguin.id].email = email
        return True


class Passwords:
    async def hash(self, password):
        return 'hash:' + password

    async def check(self, password, stored):
        return stored == 'hash:' + password


def penguin(number, name, email=''):
    return types.SimpleNamespace(id=number, username=name, email=email, password='hash:original1')


class Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.accounts = Accounts(penguin(1, 'anita', ADDRESS), penguin(2, 'beto'))
        self.redis, self.sent, self.tasks = Redis(), [], []
        self.mailer = mail.Mailer(ENV)
        self.mailer.send = self.sent.append
        self.service = mail.AccountEmail(self.accounts, Passwords(), self.redis, self.mailer,
                                         lambda work: self.tasks.append(asyncio.ensure_future(work)))

    async def delivered(self):
        await asyncio.gather(*self.tasks)
        self.tasks.clear()
        messages, self.sent[:] = list(self.sent), []
        return messages

    async def token(self):
        message, = await self.delivered()
        return re.search(r'#t=(\S+)', message.get_body(('plain',)).get_content())[1]

    async def refused(self, work, message):
        with self.assertRaises(mail.Refused) as caught:
            await work
        self.assertEqual(str(caught.exception), message)


class RecoverTests(Case):
    async def test_the_link_changes_the_password_once(self):
        self.redis.data['anita.flood'] = b'5'
        await self.service.recover(' Anita ', 'ANA@correo.mx')
        token = await self.token()
        self.assertNotIn(token, json.dumps([k + v.decode() for k, v in self.redis.data.items()]), 'only its hash is kept')
        self.assertEqual(await self.service.reset(token, 'nueva-clave'), 'Anita')
        self.assertEqual(self.accounts.penguins[1].password, 'hash:nueva-clave')
        self.assertNotIn('anita.flood', self.redis.data, 'the failed attempts are forgiven')
        await self.refused(self.service.reset(token, 'otra-clave'), mail.BAD_LINK)

    async def test_a_wrong_pair_gets_the_same_answer_and_no_mail(self):
        for name, email in (('anita', 'otra@correo.mx'), ('nadie', ADDRESS), ('beto', ADDRESS)):
            self.assertIsNone(await self.service.recover(name, email))
        self.assertEqual(await self.delivered(), [])

    async def test_a_short_password_does_not_spend_the_link(self):
        await self.service.recover('anita', ADDRESS)
        token = await self.token()
        await self.refused(self.service.reset(token, 'corta'), mail.BAD_PASSWORD)
        self.assertEqual(await self.service.reset(token, 'suficiente'), 'Anita')

    async def test_changing_the_password_or_the_address_voids_earlier_links(self):
        await self.service.recover('anita', ADDRESS)
        first = await self.token()
        await self.service.recover('anita', ADDRESS)
        second = await self.token()
        await self.service.reset(second, 'nueva-clave')
        await self.refused(self.service.reset(first, 'intruso-1'), mail.BAD_LINK)
        await self.service.recover('anita', ADDRESS)
        third = await self.token()
        self.accounts.penguins[1].email = 'nuevo@correo.mx'
        await self.refused(self.service.reset(third, 'intruso-2'), mail.BAD_LINK)

    async def test_links_expire_and_unknown_ones_are_refused(self):
        await self.service.recover('anita', ADDRESS)
        await self.delivered()
        key = next(k for k in self.redis.data if ':reset:' in k)
        self.assertEqual(self.redis.ttl[key], 3600)
        for token in ('', None, 'inventado'):
            await self.refused(self.service.reset(token, 'nueva-clave'), mail.BAD_LINK)

    async def test_at_most_three_links_an_hour_per_penguin(self):
        for _ in range(5):
            await self.service.recover('anita', ADDRESS)
        self.assertEqual(len(await self.delivered()), 3)

    async def test_connection_and_daily_limits(self):
        for _ in range(20):
            await self.service.recover('nadie', ADDRESS, '8.8.8.8')
        await self.refused(self.service.recover('nadie', ADDRESS, '8.8.8.8'), mail.TOO_MANY)
        self.mailer.max_per_day = 0
        with self.assertLogs('lab.account_email', 'ERROR'):
            await self.service.recover('anita', ADDRESS)
            self.assertEqual(await self.delivered(), [])


class AddressTests(Case):
    async def test_the_address_is_stored_only_after_opening_the_link(self):
        await self.service.request_email('beto', 'original1', 'beto@correo.mx')
        token = await self.token()
        self.assertEqual(self.accounts.penguins[2].email, '')
        self.assertEqual(await self.service.confirm_email(token), 'Beto')
        self.assertEqual(self.accounts.penguins[2].email, 'beto@correo.mx')
        self.assertEqual(await self.delivered(), [], 'there was no earlier address to warn')
        await self.refused(self.service.confirm_email(token), mail.BAD_LINK)

    async def test_the_earlier_address_is_warned(self):
        await self.service.request_email('anita', 'original1', 'nuevo@correo.mx')
        await self.service.confirm_email(await self.token())
        warning, = await self.delivered()
        self.assertEqual(warning['To'], ADDRESS)
        self.assertNotIn('nuevo@correo.mx', warning.as_string())

    async def test_five_wrong_passwords_close_the_form_for_that_penguin(self):
        for name in ('anita', 'nadie'):
            for _ in range(5):
                await self.refused(self.service.request_email(name, 'mala', ADDRESS), mail.BAD_LOGIN)
            await self.refused(self.service.request_email(name, 'original1', ADDRESS), mail.TOO_MANY)
        await self.service.request_email('beto', 'original1', 'beto@correo.mx')
        self.assertEqual(len(await self.delivered()), 1)

    async def test_nobody_can_flood_a_mailbox_or_collect_penguins(self):
        for number in range(10, 16):
            self.accounts.penguins[number] = penguin(number, f'ave{number}')
            await self.service.after_signup(self.accounts.penguins[number], 'victima@correo.mx')
        self.assertEqual(len(await self.delivered()), 3)
        for number in range(20, 25):
            self.accounts.penguins[number] = penguin(number, f'ave{number}', 'lleno@correo.mx')
        await self.service.request_email('beto', 'original1', 'lleno@correo.mx')
        await self.refused(self.service.confirm_email(await self.token()), mail.EMAIL_FULL)

    async def test_signup_ignores_a_missing_or_bad_address(self):
        for email in ('', None, 'x', 'lab@example.com'):
            await self.service.after_signup(self.accounts.penguins[2], email)
        self.assertEqual(await self.delivered(), [])


class MailTests(Case):
    def test_addresses(self):
        for good in (' Ana.B+juego@Correo.MX ', 'a@sub.dominio.com', "o'neil@correo.ie"):
            self.assertEqual(mail.clean_email(good), good.strip().lower())
        for bad in ('', None, 'ana', 'ana@', '@x.com', 'a b@x.com', 'a@x', 'a@x.com\nBcc: b@y.com', 'a@x.com,b@y.com', 'a..b@x.com',
                    'a@-x.com', 'bot@example.com', 'bot@lab.test', 'bot@clubpenguin.local', 'x' * 250 + '@x.com'):
            self.assertIsNone(mail.clean_email(bad), bad)

    async def test_without_credentials_nothing_is_offered(self):
        self.mailer.password = ''
        await self.refused(self.service.recover('anita', ADDRESS), mail.UNAVAILABLE)
        await self.service.after_signup(self.accounts.penguins[2], ADDRESS)
        self.assertEqual(self.tasks, [])

    async def test_failures_are_retried_once_and_logged_without_the_address(self):
        attempts = []

        def fail(_):
            attempts.append(1)
            raise mail.smtplib.SMTPRecipientsRefused({ADDRESS: (550, b'no')})
        self.mailer.send = fail
        with self.assertLogs('lab.account_email', 'WARNING') as logs:
            await self.service.recover('anita', ADDRESS)
            await self.delivered()
        self.assertEqual(len(attempts), 2)
        self.assertNotIn(ADDRESS, ''.join(logs.output))

    def test_mail_goes_over_verified_tls_from_the_site(self):
        message = mail.Mailer(ENV).message(ADDRESS, 'Hola', ['Uno', 'Dos <b>'], ('Abrir', 'https://aipenguins.xyz/x#t=1'))
        self.assertEqual(message['From'], 'AI Penguins <no-reply@aipenguins.xyz>')
        self.assertIn('Dos &lt;b&gt;', message.get_body(('html',)).get_content())
        with mock.patch.object(mail.smtplib, 'SMTP_SSL') as smtp:
            mail.Mailer(ENV).send(message)
        self.assertEqual(smtp.call_args.args, ('smtp.invalid', 465))
        self.assertTrue(smtp.call_args.kwargs['context'].check_hostname)
        smtp.return_value.login.assert_called_once_with('user', 'secret')
        with self.assertRaises(ValueError):
            mail.Mailer({**ENV, 'LAB_SMTP_TLS': 'off'})


if __name__ == '__main__':
    unittest.main()
