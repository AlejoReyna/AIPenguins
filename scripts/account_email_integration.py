"""Password recovery by e-mail against real Dash, PostgreSQL, Redis and Houdini login.

A tiny SMTP server inside the dash container receives the messages: the test network has no
route out, so nothing can reach a real mailbox. Used by test-containers.py.
"""
SMTP_PORT = 2525
DASH_ENV = ['-e', 'LAB_SMTP_HOST=127.0.0.1', '-e', f'LAB_SMTP_PORT={SMTP_PORT}', '-e', 'LAB_SMTP_TLS=off',
            '-e', 'LAB_SMTP_USER=lab', '-e', 'LAB_SMTP_PASSWORD=lab', '-e', 'PLAY_URL=https://lab.test']

SCRIPT = r'''
import email, json, queue, re, socketserver, sys, threading, urllib.error
from email import policy

inbox = queue.Queue()

class Smtp(socketserver.StreamRequestHandler):
    def handle(self):
        say = lambda line: self.wfile.write(line.encode() + b'\r\n')
        say('220 lab')
        while line := self.rfile.readline().decode().strip():
            verb = line.split()[0].upper()
            if verb == 'EHLO':
                say('250-lab'); say('250 AUTH PLAIN')
            elif verb == 'AUTH':
                say('235 ok')
            elif verb == 'DATA':
                say('354 go')
                body = b''
                while (part := self.rfile.readline()) != b'.\r\n':
                    body += part
                inbox.put(email.message_from_bytes(body, policy=policy.default)); say('250 ok')
            elif verb == 'QUIT':
                say('221 bye'); return
            else:
                say('250 ok')

socketserver.ThreadingTCPServer.allow_reuse_address = True
server = socketserver.ThreadingTCPServer(('127.0.0.1', %(port)d), Smtp)
threading.Thread(target=server.serve_forever, daemon=True).start()

def link(to, page):
    message = inbox.get(timeout=20)
    assert message['To'] == to, 'the message went to another address'
    found = re.search(r'https://lab\.test/' + re.escape(page) + r'#t=(\S+)', message.get_body(('plain',)).get_content())
    assert found, 'the message has no link'
    return found[1]

def account(path, **fields):
    request = urllib.request.Request(sys.argv[1] + '/account/' + path, data=urllib.parse.urlencode(fields).encode())
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, {}

def login(name, password):
    """'ok' or the game's error code."""
    client = Client('login', 6112)
    try:
        key = client.handshake()
        hashed = swap(digest(swap(digest(password).upper()) + key + 'Y(02.>\'H}t":E1'))
        client.send('<msg t="sys"><body action="login" r="0"><login z="w1">'
                    f'<nick><![CDATA[{name}]]></nick><pword><![CDATA[{password and hashed}]]></pword></login></body></msg>')
        fields = client.receive().strip('%%').split('%%')
        return 'ok' if fields[1] == 'l' else fields[3]
    finally:
        client.close()

address = 'ci-' + secrets.token_hex(4) + '@aipenguins.xyz'
name, old = register('http://dash:3000', address)
other, others_password = register('http://dash:3000')
assert login(name, old) == 'ok'
status, body = account('email/confirm', token=link(address, 'correo.html'))
assert (status, body.get('name')) == (200, name.title()), (status, body)

# Five wrong passwords lock this penguin, and only this one.
codes = [login(name, 'wrong-password') for _ in range(5)]
assert codes == ['101'] * 4 + ['150'], codes
assert login(name, old) == '150', 'locked even with the right password'
assert login(other, others_password) == 'ok', 'somebody else was locked too'

assert account('recover', name=name, email='somebody-else@aipenguins.xyz')[0] == 200
assert account('recover', name=name, email=address)[0] == 200
token = link(address, 'recuperar.html')
assert inbox.empty(), 'the wrong pair also got a message'
new = secrets.token_urlsafe(12)
assert account('reset', token=token, password=new) == (200, {'ok': True, 'name': name.title()})
assert login(name, new) == 'ok', 'the new password does not work'
assert login(name, old) == '101', 'the old password still works'
assert account('reset', token=token, password=old)[0] == 400, 'the link worked twice'
print('PASS: signup mail, address confirmation and password recovery work; lockouts are per penguin.')
''' % {'port': SMTP_PORT}


def check_account_email(root, exec_script, dash, account_url):
    smoke = (root / 'scripts/game-smoke.py').read_text()
    helpers = smoke.rsplit("\nif __name__ == '__main__':", 1)[0]
    print(exec_script(dash, helpers + SCRIPT, account_url).stdout.strip())
