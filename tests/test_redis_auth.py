"""The Redis password reaches Houdini, Dash and the exporter without upstream changes."""
import ast
import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

RUNTIME = Path(__file__).resolve().parents[1] / 'containers/runtime'


def _redis_address():
    """Load only run.py's redis_address (importing run.py would start a server)."""
    tree = ast.parse((RUNTIME / 'run.py').read_text())
    keep = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))
            or (isinstance(n, ast.FunctionDef) and n.name == 'redis_address')]
    namespace = {}
    exec(compile(ast.Module(body=keep, type_ignores=[]), 'run.py', 'exec'), namespace)
    return namespace['redis_address']


def _lab_config(env):
    stub = types.ModuleType('dash.settings')
    with mock.patch.dict(os.environ, env, clear=True), \
            mock.patch.dict(sys.modules, {'dash': types.ModuleType('dash'), 'dash.settings': stub}):
        spec = importlib.util.spec_from_file_location('lab_config_under_test', RUNTIME / 'lab_config.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


class RedisAuthTest(unittest.TestCase):
    def test_houdini_address_without_password_is_the_host(self):
        with mock.patch.dict(os.environ, {'REDIS_HOST': 'redis'}, clear=True):
            self.assertEqual(_redis_address()(), 'redis')

    def test_houdini_address_carries_quoted_password(self):
        with mock.patch.dict(os.environ, {'REDIS_HOST': 'redis', 'REDIS_PASSWORD': 'a/b@c:d'}, clear=True):
            address = _redis_address()()
        self.assertEqual(address, ':a%2Fb%40c%3Ad@redis')
        try:
            from redis.connection import parse_url
        except ImportError:
            self.skipTest('redis-py is not installed')
        # Houdini and Dash build the URL like this; redis-py must parse the password back.
        parsed = parse_url(f'redis://{address}:6379')
        self.assertEqual((parsed['password'], parsed['host'], parsed['port']), ('a/b@c:d', 'redis', 6379))

    def test_dash_config_matches(self):
        env = {'POSTGRES_PASSWORD': 'x', 'REDIS_HOST': 'redis'}
        self.assertEqual(_lab_config(env).REDIS_ADDRESS, 'redis')
        self.assertEqual(_lab_config({**env, 'REDIS_PASSWORD': 'p@ss'}).REDIS_ADDRESS, ':p%40ss@redis')


if __name__ == '__main__':
    unittest.main()
