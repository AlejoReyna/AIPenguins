"""Pass Kubernetes environment configuration into the upstream entrypoints."""
import os
import runpy
import sys
from urllib.parse import quote


def redis_address():
    """Host for Houdini/Dash, which build redis://{address}:{port} and have no password option.

    With REDIS_PASSWORD set, the credential rides in the URL userinfo (redis://:secret@host:port).
    sys.argv is rewritten in-process, so /proc/<pid>/cmdline still shows only `python /app/run.py`.
    """
    host = os.environ.get('REDIS_HOST', 'redis')
    password = os.environ.get('REDIS_PASSWORD', '')
    return f':{quote(password, safe="")}@{host}' if password else host


mode = os.environ.get('MODE', 'login')
if mode == 'puffle':
    runpy.run_module('production.puffle.broker', run_name='__main__')
elif mode == 'exporter':
    runpy.run_path('/app/exporter.py', run_name='__main__')
elif mode == 'proxy':
    runpy.run_path('/app/socket_proxy.py', run_name='__main__')
elif mode == 'panel':
    runpy.run_path('/app/panel_summary.py', run_name='__main__')
elif mode == 'dialog':
    runpy.run_path('/app/dialog_feed.py', run_name='__main__')
elif mode == 'dash':
    os.chdir('/app/dash')
    sys.path.insert(0, '/app/dash')
    import lab_account_email
    lab_account_email.install()
    sys.argv = ['bootstrap.py', '--config', 'lab_config.py']
    runpy.run_path('bootstrap.py', run_name='__main__')
elif mode in ('login', 'world'):
    os.chdir('/app/houdini')
    sys.path.insert(0, '/app/houdini')
    if mode == 'world':
        from production.puffle.world import install
        install()
        sys.path.insert(0, '/app')
        from production.lab.party_world import install as install_party
        install_party()
        from production.lab.holiday_party import install as install_holiday_party
        install_holiday_party()
        from production.lab.disable_tutorial import install as install_disable_tutorial
        install_disable_tutorial()
        # Last, so its chat wrapper runs before /party, the AI penguins and the broadcast.
        from production.lab.moderation import install as install_moderation
        install_moderation()
    sys.argv = [
        'bootstrap.py', mode,
        '--address', '0.0.0.0',
        '--port', os.environ.get('PORT', '6112' if mode == 'login' else '9876'),
        '--database-address', os.environ.get('POSTGRES_HOST', 'postgres'),
        '--database-name', os.environ.get('POSTGRES_DB', 'houdini'),
        '--database-username', os.environ.get('POSTGRES_USER', 'houdini'),
        '--database-password', os.environ['POSTGRES_PASSWORD'],
        '--redis-address', redis_address(),
        '--capacity', os.environ.get('WORLD_CAPACITY', '20'),
        '--lang', 'es', '--single-client-mode', '--default-client', 'vanilla',
        '--default-version', '253',
    ]
    if mode == 'world':
        sys.argv += ['-id', '3101', '--name', 'Glaciar']
    runpy.run_path('bootstrap.py', run_name='__main__')
else:
    raise SystemExit(f'Unknown MODE: {mode}')

