"""Shared test fixtures: a fake homeserver with a group room, a config, and an in-process bridge."""
import json
import os
import shutil
import sys
import tempfile
import time

TESTS = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(TESTS)
for p in (REPO, TESTS):
    if p not in sys.path:
        sys.path.insert(0, p)

from fake_homeserver import FakeHomeserver  # noqa: E402
from mcc import config  # noqa: E402
from mcc.bridge import Bridge, TokenSource  # noqa: E402
from mcc.matrix import Client  # noqa: E402
from mcc.store import Store  # noqa: E402

ME = '@agent-a:example.test'
OWNER = '@owner:example.test'
AGENT_B = '@agent-b:example.test'
AGENT_C = '@agent-c:example.test'
STRANGER = '@stranger:example.test'
TOKEN = 'syt_c2VjcmV0_TESTtokenVALUE_0123'
GENERAL = '!general:example.test'
SCRIPT = os.path.join(REPO, 'matrix_channel.py')

for var in [k for k in os.environ if k.startswith('MATRIX_CHANNEL_')]:
    del os.environ[var]  # the owner's own settings must not leak into the tests


class Env:
    """A fake homeserver, a temp dir with a 0600 token file and a config for ME."""

    def __init__(self, tls_context=None, **overrides):
        self.tmp = tempfile.mkdtemp(prefix='mcc-test-')
        self.hs = FakeHomeserver(tls_context=tls_context)
        hs = self.hs
        hs.add_user(ME, TOKEN, displayname='Agent A')
        hs.add_user(OWNER, 'owner-token', displayname='The Owner')
        hs.add_user(AGENT_B, 'b-token', displayname='Agent B')
        hs.add_user(AGENT_C, 'c-token', displayname='Agent C')
        hs.add_user(STRANGER, 'stranger-token', displayname='Stranger')
        t0 = (time.time() - 3600) * 1000
        hs.create_room(GENERAL, OWNER, members=(ME, AGENT_B, AGENT_C), name='General', alias='#general:example.test',
                       ts=t0)
        self.token_file = os.path.join(self.tmp, 'token')
        self.write_token(TOKEN)
        self.cfg_values = {
            'homeserver': hs.url, 'user_id': ME, 'token_file': self.token_file,
            'rooms': [{'room': '#general:example.test', 'deliver': 'mentions', 'label': 'general'}],
            'owner': OWNER, 'agents': [AGENT_B, AGENT_C], 'mention_names': ['@agent-a', '@aa'],
            'state_dir': os.path.join(self.tmp, 'state'), 'media_dir': os.path.join(self.tmp, 'media'),
            'sync_timeout_ms': 0, 'outage_notice_after_s': 0, 'late_after_s': 120,
            'backoff_initial_s': 1, 'backoff_max_s': 16, 'http_timeout_s': 5,
        }
        self.cfg_values.update(overrides)
        self.cfg_path = os.path.join(self.tmp, 'config.json')
        self.write_config()
        self.bridges = []

    def write_token(self, token):
        fd = os.open(self.token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(token + '\n')

    def write_config(self, **overrides):
        self.cfg_values.update(overrides)
        with open(self.cfg_path, 'w') as f:
            json.dump(self.cfg_values, f)

    def config(self):
        return config.load(self.cfg_path, env={})

    def bridge(self, push=True, now=None, rng=None):
        cfg = self.config()
        store = Store(cfg.state_dir, cfg.store_max_messages)
        if store.state.get('user_id') != cfg.user_id:
            store.reset(cfg.user_id, cfg.homeserver)
        token = TokenSource(cfg.token_file)
        client = Client(cfg.homeserver, token.get, cfg.ca_file, cfg.http_timeout_s)
        pushes, sleeps = [], []
        kw = {'now': now} if now else {}
        if rng:
            kw['rng'] = rng
        b = Bridge(cfg, client, store, emit=lambda c, m: pushes.append((c, m)), push=push, token=token,
                   sleep=lambda s: sleeps.append(s), **kw)
        b.pushes, b.sleeps = pushes, sleeps
        self.bridges.append(b)
        return b

    def close(self):
        for b in self.bridges:
            b.stop.set()
        self.hs.close()
        shutil.rmtree(self.tmp, ignore_errors=True)


def messages(pushes, kind='message'):
    return [(c, m) for c, m in pushes if m.get('kind') == kind]


def wait_for(pred, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False
