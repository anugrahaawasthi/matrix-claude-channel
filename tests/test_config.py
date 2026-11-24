"""Configuration, the token file, TLS verification, and the check/login commands."""
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import unittest

from helpers import ME, SCRIPT, TOKEN, Env
from mcc import cli, config
from mcc.matrix import Client, NetworkError


class ConfigLoading(unittest.TestCase):
    def setUp(self):
        self.env = Env()

    def tearDown(self):
        self.env.close()

    def load(self, **changes):
        self.env.write_config(**changes)
        return self.env.config()

    def test_valid(self):
        c = self.load()
        self.assertEqual((c.user_id, c.localpart, c.server_name), (ME, 'agent-a', 'example.test'))
        self.assertEqual(c.rooms[0], {'room': '#general:example.test', 'deliver': 'mentions', 'label': 'general'})

    def test_rejections(self):
        bad = [
            ({'homeserver': 'http://matrix.example.org'}, 'https'),
            ({'homeserver': 'https://user:pw@matrix.example.org'}, 'credentials'),
            ({'user_id': 'agent-a'}, 'user_id'),
            ({'rooms': ['general']}, 'room id'),
            ({'rooms': [{'room': '!a:example.test', 'deliver': 'sometimes'}]}, 'deliver'),
            ({'rooms': [], 'dm_invites_from': []}, 'at least one room'),
            ({'access_token': 'x'}, 'token_file'),
            ({'colour': 'blue'}, 'unknown configuration keys'),
            ({'owner': 'owner'}, 'owner'),
            ({'max_download_bytes': -1}, 'max_download_bytes'),
            ({'msgtype': 'm.emote'}, 'msgtype'),
            ({'media_dir': '/tmp/a"b'}, 'media_dir'),
            ({'ca_file': '/nonexistent/ca.pem'}, 'ca_file'),
        ]
        original = dict(self.env.cfg_values)
        for change, words in bad:
            self.env.cfg_values = dict(original)
            with self.assertRaises(config.ConfigError, msg=change) as cm:
                self.load(**change)
            self.assertIn(words, str(cm.exception), change)

    def test_room_v12_ids_and_loopback_http(self):
        c = self.load(rooms=['!AbCdEf123', {'room': '!x:example.test:8448', 'deliver': 'all'}],
                      homeserver='http://localhost:8008/')
        self.assertEqual([r['room'] for r in c.rooms], ['!AbCdEf123', '!x:example.test:8448'])
        self.assertEqual(c.homeserver, 'http://localhost:8008')

    def test_environment_overrides_and_relative_paths(self):
        d = tempfile.mkdtemp(dir=self.env.tmp)
        path = os.path.join(d, 'c.json')
        with open(path, 'w') as f:
            json.dump({'homeserver': 'https://hs.example.org', 'user_id': ME, 'token_file': 'tok',
                       'rooms': ['!a:example.org']}, f)
        c = config.load(path, env={'MATRIX_CHANNEL_STATE_DIR': '/tmp/somewhere'})
        self.assertEqual(c.token_file, os.path.join(d, 'tok'))
        self.assertEqual(c.state_dir, '/tmp/somewhere')
        self.assertEqual(c.media_dir, '/tmp/somewhere/media')
        c = config.load(None, env={'MATRIX_CHANNEL_CONFIG': path, 'MATRIX_CHANNEL_HOMESERVER': 'https://b.example'})
        self.assertEqual(c.homeserver, 'https://b.example')

    def test_token_file_rules(self):
        self.assertEqual(config.read_token(self.env.token_file), TOKEN)
        os.chmod(self.env.token_file, 0o640)
        with self.assertRaises(config.ConfigError) as cm:
            config.read_token(self.env.token_file)
        self.assertIn('chmod 600', str(cm.exception))
        self.assertNotIn(TOKEN, str(cm.exception))
        os.chmod(self.env.token_file, 0o600)
        with open(self.env.token_file, 'w') as f:
            f.write('two tokens\n')
        with self.assertRaises(config.ConfigError):
            config.read_token(self.env.token_file)
        with self.assertRaises(config.ConfigError):
            config.read_token(os.path.join(self.env.tmp, 'missing'))
        p = os.path.join(self.env.tmp, 'new-token')
        config.write_token(p, 'abc')
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError):
            config.write_token(p, 'def')
        config.write_token(p, 'def', force=True)
        self.assertEqual(config.read_token(p), 'def')

    def test_single_instance_per_state_dir(self):
        c = self.env.config()
        a = cli.build(c, push=True)
        b = cli.build(c, push=True)
        self.assertTrue(a.primary)
        self.assertFalse(b.primary)


class Commands(unittest.TestCase):
    def setUp(self):
        self.env = Env()

    def tearDown(self):
        self.env.close()

    def run_cli(self, *args, stdin=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith('MATRIX_CHANNEL_')}
        return subprocess.run([sys.executable, '-I', SCRIPT, '--config', self.env.cfg_path] + list(args),
                              input=stdin, capture_output=True, text=True, env=env, timeout=60)

    def test_check(self):
        r = self.run_cli('check')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('accepts the token', r.stdout)
        self.assertIn('#general:example.test -> !general:example.test: joined', r.stdout)
        self.assertNotIn(TOKEN, r.stdout + r.stderr)
        os.chmod(self.env.token_file, 0o644)
        r = self.run_cli('check')
        self.assertEqual(r.returncode, 1)
        self.assertIn('chmod 600', r.stdout)

    def test_login_writes_a_0600_token_file(self):
        self.env.hs.add_user(ME, password='correct horse')
        new = os.path.join(self.env.tmp, 'sub', 'token')
        self.env.write_config(token_file=new)
        r = self.run_cli('login', '--password-stdin', stdin='wrong\n')
        self.assertEqual(r.returncode, 1)
        self.assertFalse(os.path.exists(new))
        r = self.run_cli('login', '--password-stdin', stdin='correct horse\n')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.stat(new).st_mode & 0o777, 0o600)
        token = config.read_token(new)
        self.assertEqual(self.env.hs.tokens[token], ME)
        self.assertNotIn(token, r.stdout + r.stderr)
        self.assertNotIn('correct horse', r.stdout + r.stderr)
        self.assertIn('Logged in as %s' % ME, r.stdout)
        r = self.run_cli('login', '--password-stdin', stdin='correct horse\n')
        self.assertEqual(r.returncode, 2)  # refuses to overwrite without --force


class Tls(unittest.TestCase):
    """HTTPS with normal verification: an unknown CA fails, the configured ca_file works."""

    @classmethod
    def setUpClass(cls):
        cls.openssl = shutil.which('openssl')
        if not cls.openssl:
            raise unittest.SkipTest('openssl not found')
        cls.dir = tempfile.mkdtemp(prefix='mcc-tls-')
        d = cls.dir

        def run(*args):
            subprocess.run([cls.openssl] + list(args), cwd=d, check=True, capture_output=True, timeout=60)

        with open(os.path.join(d, 'ext.cnf'), 'w') as f:
            f.write('subjectAltName=IP:127.0.0.1,DNS:localhost\nbasicConstraints=CA:FALSE\n'
                    'keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n'
                    'subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n')
        try:
            run('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', 'ca.key', '-out', 'ca.pem', '-days', '2',
                '-subj', '/CN=matrix-claude-channel test CA', '-addext', 'basicConstraints=critical,CA:TRUE',
                '-addext', 'keyUsage=critical,keyCertSign,cRLSign')
            run('req', '-newkey', 'rsa:2048', '-nodes', '-keyout', 'srv.key', '-out', 'srv.csr', '-subj', '/CN=127.0.0.1')
            run('x509', '-req', '-in', 'srv.csr', '-CA', 'ca.pem', '-CAkey', 'ca.key', '-CAcreateserial',
                '-out', 'srv.pem', '-days', '2', '-extfile', 'ext.cnf')
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            shutil.rmtree(d, ignore_errors=True)
            raise unittest.SkipTest('could not make test certificates: %s' % e)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def setUp(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(os.path.join(self.dir, 'srv.pem'), os.path.join(self.dir, 'srv.key'))
        self.env = Env(tls_context=ctx)

    def tearDown(self):
        self.env.close()

    def test_unknown_ca_fails_and_ca_file_works(self):
        c = Client(self.env.hs.url, lambda: TOKEN)
        with self.assertRaises(NetworkError) as cm:
            c.whoami()
        self.assertIn('certificate', str(cm.exception).lower())
        c = Client(self.env.hs.url, lambda: TOKEN, ca_file=os.path.join(self.dir, 'ca.pem'))
        self.assertEqual(c.whoami()['user_id'], ME)
        # and the host name is still checked: "localhost" is in the certificate, other names are not
        c = Client(self.env.hs.url.replace('127.0.0.1', 'localhost'), lambda: TOKEN,
                   ca_file=os.path.join(self.dir, 'ca.pem'))
        self.assertEqual(c.whoami()['user_id'], ME)

    def test_bridge_over_https(self):
        self.env.write_config(ca_file=os.path.join(self.dir, 'ca.pem'))
        b = self.env.bridge()
        self.assertTrue(b.step())


if __name__ == '__main__':
    unittest.main()
