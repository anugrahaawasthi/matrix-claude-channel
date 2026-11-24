"""Configuration: a JSON file plus environment overrides.

The access token is never part of the configuration itself: `token_file` names a file that must
be a regular file owned by the current user with no group or other permissions (mode 0600).
"""
import json
import os
import re
import stat
import urllib.parse

ENV_CONFIG = 'MATRIX_CHANNEL_CONFIG'
ENV_PUSH = 'MATRIX_CHANNEL_PUSH'
ENV_OVERRIDES = {
    'MATRIX_CHANNEL_HOMESERVER': 'homeserver',
    'MATRIX_CHANNEL_USER_ID': 'user_id',
    'MATRIX_CHANNEL_TOKEN_FILE': 'token_file',
    'MATRIX_CHANNEL_CA_FILE': 'ca_file',
    'MATRIX_CHANNEL_STATE_DIR': 'state_dir',
    'MATRIX_CHANNEL_MEDIA_DIR': 'media_dir',
}

DELIVER_MODES = ('auto', 'mentions', 'all', 'none')
MiB = 1024 * 1024

DEFAULTS = {
    'homeserver': '',
    'user_id': '',
    'token_file': '',
    'ca_file': None,
    'rooms': [],
    'default_room': None,
    'owner': None,
    'agents': [],
    'allowed_senders': None,
    'mention_names': [],
    'room_mentions': True,
    'dm_invites_from': [],
    'state_dir': None,
    'media_dir': None,
    'download_media': True,
    'max_download_bytes': 25 * MiB,
    'max_upload_bytes': 50 * MiB,
    'msgtype': 'm.text',
    'read_receipts': True,
    'set_presence': 'online',
    'sync_timeout_ms': 25000,
    'http_timeout_s': 30,
    'timeline_limit': 50,
    'max_backfill': 500,
    'outage_notice_after_s': 30,
    'late_after_s': 120,
    'backoff_initial_s': 1.0,
    'backoff_max_s': 60.0,
    'batch_max_messages': 40,
    'max_push_chars': 12000,
    'max_message_chars': 6000,
    'store_max_messages': 5000,
}

# Matrix identifier grammars (Appendices, "Identifier Grammar"):
# https://spec.matrix.org/v1.19/appendices/#identifier-grammar
SERVER_NAME = r'(?:[A-Za-z0-9.\-]+|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?'
USER_ID_RE = re.compile(r'^@[^:\s]+:' + SERVER_NAME + r'$')
ROOM_ALIAS_RE = re.compile(r'^#[^:\s]+:' + SERVER_NAME + r'$')
# Room IDs: "!opaque:server" before room version 12, "!opaque" from room version 12 on.
ROOM_ID_RE = re.compile(r'^![^\s:]+(?::' + SERVER_NAME + r')?$')
LABEL_RE = re.compile(r'^[A-Za-z0-9_.\-]{1,40}$')
LOOPBACK = ('localhost', '127.0.0.1', '::1')
UNSAFE_PATH_CHARS = set('"<>&\n\r\t')


class ConfigError(Exception):
    pass


class Config:
    """Validated settings. Attribute names are the JSON keys."""

    def __init__(self, values, path=None):
        self.path = path
        for k, v in values.items():
            setattr(self, k, v)

    @property
    def localpart(self):
        return self.user_id[1:].split(':', 1)[0]

    @property
    def server_name(self):
        return self.user_id.split(':', 1)[1]


def _expand(path, base):
    if not path:
        return path
    path = os.path.expanduser(str(path))
    if not os.path.isabs(path) and base:
        path = os.path.join(base, path)
    return os.path.normpath(path)


def _check_homeserver(url):
    parts = urllib.parse.urlsplit(url or '')
    if parts.scheme not in ('https', 'http') or not parts.hostname:
        raise ConfigError('homeserver must be an https:// URL (got %r)' % (url,))
    if parts.scheme == 'http' and parts.hostname not in LOOPBACK:
        raise ConfigError('homeserver must use https:// (plain http is only accepted for localhost)')
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ConfigError('homeserver must be a plain base URL, without credentials, query or fragment')
    return url.rstrip('/')


def _str_list(values, key, check=None):
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise ConfigError('%s must be a list of strings' % key)
    for v in values:
        if check and not check.match(v):
            raise ConfigError('%s: %r is not a valid Matrix user id' % (key, v))
    return list(values)


def _rooms(entries):
    if not isinstance(entries, list):
        raise ConfigError('rooms must be a list')
    rooms, labels = [], set()
    for e in entries:
        if isinstance(e, str):
            e = {'room': e}
        if not isinstance(e, dict) or not isinstance(e.get('room'), str):
            raise ConfigError('each rooms entry must be a room id/alias or {"room": ..., "deliver": ..., "label": ...}')
        rid = e['room'].strip()
        if not (ROOM_ID_RE.match(rid) or ROOM_ALIAS_RE.match(rid)):
            raise ConfigError('rooms: %r is neither a room id (!...) nor a room alias (#name:server)' % rid)
        deliver = e.get('deliver', 'auto')
        if deliver not in DELIVER_MODES:
            raise ConfigError('rooms: deliver for %s must be one of %s' % (rid, ', '.join(DELIVER_MODES)))
        label = e.get('label')
        if label is None and rid.startswith('#'):
            label = re.sub(r'[^A-Za-z0-9_.\-]', '_', rid[1:].split(':', 1)[0])[:40] or None
        if label is not None and not (isinstance(label, str) and LABEL_RE.match(label)):
            raise ConfigError('rooms: label %r must be 1-40 letters, digits, ".", "_" or "-"' % (label,))
        if label and label in labels:
            raise ConfigError('rooms: label %r is used twice' % label)
        if label:
            labels.add(label)
        rooms.append({'room': rid, 'deliver': deliver, 'label': label})
    return rooms


def load(path=None, env=None):
    """Read the JSON file (path, or $MATRIX_CHANNEL_CONFIG), apply environment overrides, validate."""
    env = os.environ if env is None else env
    path = path or env.get(ENV_CONFIG)
    values = dict(DEFAULTS)
    base = None
    if path:
        path = os.path.abspath(os.path.expanduser(path))
        base = os.path.dirname(path)
        try:
            with open(path, encoding='utf-8') as f:
                data = json.load(f)
        except OSError as e:
            raise ConfigError('cannot read the configuration file %s: %s' % (path, e.strerror or e))
        except ValueError as e:
            raise ConfigError('the configuration file %s is not valid JSON: %s' % (path, e))
        if not isinstance(data, dict):
            raise ConfigError('the configuration file must hold a JSON object')
        if 'access_token' in data:
            raise ConfigError('put the access token in token_file, not in the configuration')
        unknown = sorted(k for k in data if k not in DEFAULTS and not k.startswith('_'))
        if unknown:
            raise ConfigError('unknown configuration keys: %s' % ', '.join(unknown))
        values.update(data)
    for var, key in ENV_OVERRIDES.items():
        if env.get(var):
            values[key] = env[var]

    values['homeserver'] = _check_homeserver(values['homeserver'])
    if not isinstance(values['user_id'], str) or not USER_ID_RE.match(values['user_id']):
        raise ConfigError('user_id must be a full Matrix user id such as @agent:example.org')
    if not values['token_file']:
        raise ConfigError('token_file is required (a file holding the access token, mode 0600)')
    values['token_file'] = _expand(values['token_file'], base)
    values['ca_file'] = _expand(values['ca_file'], base) if values['ca_file'] else None
    if values['ca_file'] and not os.path.isfile(values['ca_file']):
        raise ConfigError('ca_file %s does not exist' % values['ca_file'])

    values['rooms'] = _rooms(values['rooms'])
    values['agents'] = _str_list(values['agents'], 'agents', USER_ID_RE)
    values['dm_invites_from'] = _str_list(values['dm_invites_from'], 'dm_invites_from', USER_ID_RE)
    values['mention_names'] = [n.strip() for n in _str_list(values['mention_names'], 'mention_names') if n.strip()]
    if values['allowed_senders'] is not None:
        values['allowed_senders'] = _str_list(values['allowed_senders'], 'allowed_senders', USER_ID_RE)
    if values['owner'] is not None and not (isinstance(values['owner'], str) and USER_ID_RE.match(values['owner'])):
        raise ConfigError('owner must be a Matrix user id such as @owner:example.org')
    if not values['rooms'] and not values['dm_invites_from']:
        raise ConfigError('configure at least one room (rooms) or accept direct chats (dm_invites_from)')
    if values['msgtype'] not in ('m.text', 'm.notice'):
        raise ConfigError('msgtype must be m.text or m.notice')
    if values['set_presence'] not in ('online', 'unavailable', 'offline'):
        raise ConfigError('set_presence must be online, unavailable or offline')

    ints = ('max_download_bytes', 'max_upload_bytes', 'sync_timeout_ms', 'http_timeout_s', 'timeline_limit',
            'max_backfill', 'outage_notice_after_s', 'late_after_s', 'batch_max_messages', 'max_push_chars',
            'max_message_chars', 'store_max_messages')
    for k in ints:
        if isinstance(values[k], bool) or not isinstance(values[k], int) or values[k] < 0:
            raise ConfigError('%s must be a non-negative integer' % k)
    for k in ('backoff_initial_s', 'backoff_max_s'):
        if isinstance(values[k], bool) or not isinstance(values[k], (int, float)) or values[k] <= 0:
            raise ConfigError('%s must be a positive number' % k)
    values['timeline_limit'] = max(1, min(values['timeline_limit'], 500))
    values['batch_max_messages'] = max(1, values['batch_max_messages'])
    values['max_push_chars'] = max(1000, values['max_push_chars'])
    values['max_message_chars'] = max(200, values['max_message_chars'])
    values['store_max_messages'] = max(100, values['store_max_messages'])

    state_default = os.path.join('~', '.local', 'state', 'matrix-claude-channel',
                                 re.sub(r'[^A-Za-z0-9_.\-]', '_', values['user_id'][1:]))
    values['state_dir'] = _expand(values['state_dir'] or state_default, base)
    values['media_dir'] = _expand(values['media_dir'] or os.path.join(values['state_dir'], 'media'), base)
    for k in ('state_dir', 'media_dir'):
        if UNSAFE_PATH_CHARS & set(values[k]):
            raise ConfigError('%s must not contain quotes, <, >, & or control characters' % k)
    if values['default_room'] is not None and not isinstance(values['default_room'], str):
        raise ConfigError('default_room must be a room id, alias or label')
    return Config(values, path)


def read_token(path):
    """Return the access token from `path`, refusing files that others could read.

    The token itself never appears in an error message.
    """
    try:
        st = os.stat(path)
    except OSError as e:
        raise ConfigError('cannot read token_file %s: %s' % (path, e.strerror or e))
    if not stat.S_ISREG(st.st_mode):
        raise ConfigError('token_file %s is not a regular file' % path)
    if st.st_mode & 0o077:
        raise ConfigError('token_file %s is readable by others (mode %o): run chmod 600 on it'
                          % (path, stat.S_IMODE(st.st_mode)))
    if hasattr(os, 'getuid') and st.st_uid != os.getuid():
        raise ConfigError('token_file %s is not owned by the current user' % path)
    try:
        with open(path, encoding='utf-8') as f:
            token = f.read().strip()
    except (OSError, UnicodeDecodeError):
        raise ConfigError('cannot read token_file %s' % path)
    if not token or any(c.isspace() for c in token) or len(token) > 4096:
        raise ConfigError('token_file %s must hold exactly one access token' % path)
    return token


def write_token(path, token, force=False):
    """Create `path` with mode 0600 holding the token (refuses to overwrite unless force)."""
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, mode=0o700, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if force:
        tmp = '%s.tmp-%d' % (path, os.getpid())
        fd = os.open(tmp, flags, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(token + '\n')
        os.replace(tmp, path)
    else:
        fd = os.open(path, flags, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(token + '\n')
