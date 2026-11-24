"""Persistent state: state.json (sync token, cursors, room data) and messages.jsonl (message log).

Both live in the state directory (mode 0700). state.json is replaced atomically (temporary file,
fsync, rename). messages.jsonl is append-only, one JSON record per line; a torn last line (crash
mid-write) is skipped on load. Every record has a local sequence number `seq` that orders all
rooms together.
"""
import copy
import errno
import json
import os
import threading
import time

try:
    import fcntl
except ImportError:  # not on Unix: no single-instance lock
    fcntl = None

STATE_VERSION = 1
DEFAULT_STATE = {
    'version': STATE_VERSION,
    'user_id': None,
    'homeserver': None,
    'next_batch': None,   # the /sync token to resume from
    'seq': 0,             # last local sequence number handed out
    'seen': {},           # room id -> seq up to which catch_up has shown that room
    'last_push': None,    # {'event_id', 'room', 'sender', 'ts', 'at'} of the last message pushed
    'aliases': {},        # room alias -> room id
    'dm_rooms': {},       # room id -> the user the direct chat is with
    'm_direct': [],       # rooms listed in this account's m.direct account data
    'joined': [],         # rooms this account was joined to at the last sync
    'rooms': {},          # room id -> {'name', 'alias', 'members': {user: name}, 'joined_count', 'encrypted', ...}
}


def atomic_write(path, data):
    """Write bytes to path atomically with mode 0600."""
    d = os.path.dirname(path)
    tmp = os.path.join(d, '.%s.tmp-%d-%d' % (os.path.basename(path), os.getpid(), threading.get_ident()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dfd = os.open(d, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def acquire_lock(state_dir):
    """Take an exclusive lock on <state_dir>/lock; returns the open fd, or None if another process
    holds it. The lock is released when the process exits."""
    if fcntl is None:
        return -1
    fd = os.open(os.path.join(state_dir, 'lock'), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        os.close(fd)
        if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
            return None
        raise
    return fd


class Store:
    def __init__(self, state_dir, max_messages=5000):
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        self.dir = state_dir
        self.state_path = os.path.join(state_dir, 'state.json')
        self.log_path = os.path.join(state_dir, 'messages.jsonl')
        self.max_messages = max_messages
        self.lock = threading.RLock()
        self.state = self._load_state()
        self.messages = self._load_messages()
        self.by_id = {m['event_id']: m for m in self.messages}
        top = max([m.get('seq', 0) for m in self.messages] or [0])
        self.state['seq'] = max(self.state.get('seq') or 0, top)

    # --- loading ------------------------------------------------------------------------------

    def _load_state(self):
        state = copy.deepcopy(DEFAULT_STATE)
        try:
            with open(self.state_path, encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get('version') == STATE_VERSION:
                state.update(data)
        except (OSError, ValueError):
            pass
        return state

    def _load_messages(self):
        out = []
        try:
            with open(self.log_path, encoding='utf-8', errors='replace') as f:
                for line in f:
                    try:
                        m = json.loads(line)
                    except ValueError:
                        continue  # a torn line from a crash
                    if isinstance(m, dict) and isinstance(m.get('event_id'), str) and isinstance(m.get('seq'), int):
                        out.append(m)
        except OSError:
            pass
        out.sort(key=lambda m: m['seq'])
        return out

    def reset(self, user_id, homeserver):
        """Start afresh (a different account or homeserver than the saved state)."""
        with self.lock:
            self.state = copy.deepcopy(DEFAULT_STATE)
            self.state.update(user_id=user_id, homeserver=homeserver)
            self.messages, self.by_id = [], {}
            self._rewrite()
            self.save()

    # --- state ---------------------------------------------------------------------------------

    def save(self):
        with self.lock:
            for attempt in range(20):
                try:
                    data = json.dumps(self.state, sort_keys=True, indent=1).encode('utf-8')
                    break
                except RuntimeError:  # another thread changed a nested dict mid-dump: try again
                    time.sleep(0.005)
            else:
                raise RuntimeError('state kept changing while being saved')
            atomic_write(self.state_path, data)

    def room(self, room_id):
        with self.lock:
            return self.state['rooms'].setdefault(room_id, {'members': {}})

    # --- messages ------------------------------------------------------------------------------

    def has(self, event_id):
        with self.lock:
            return event_id in self.by_id

    def get(self, event_id):
        with self.lock:
            m = self.by_id.get(event_id)
            return dict(m) if m else None

    def is_own(self, event_id):
        with self.lock:
            m = self.by_id.get(event_id)
            return bool(m and m.get('own'))

    def append(self, records):
        """Append new records (skipping event ids already stored); assigns seq. Returns those added."""
        with self.lock:
            added = []
            for r in records:
                if r['event_id'] in self.by_id:
                    continue
                self.state['seq'] += 1
                r = dict(r, seq=self.state['seq'])
                added.append(r)
                self.messages.append(r)
                self.by_id[r['event_id']] = r
            if added:
                fd = os.open(self.log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, 'a', encoding='utf-8') as f:
                    for r in added:
                        f.write(json.dumps(r, sort_keys=True) + '\n')
                    f.flush()
                    os.fsync(f.fileno())
                if len(self.messages) > self.max_messages * 6 // 5:
                    self.messages = self.messages[-self.max_messages:]
                    self.by_id = {m['event_id']: m for m in self.messages}
                    self._rewrite()
            return added

    def update(self, event_id, **fields):
        with self.lock:
            m = self.by_id.get(event_id)
            if not m:
                return None
            m.update(fields)
            self._rewrite()
            return dict(m)

    def _rewrite(self):
        data = ''.join(json.dumps(m, sort_keys=True) + '\n' for m in self.messages).encode('utf-8')
        atomic_write(self.log_path, data)

    def recent(self, room=None, n=20):
        with self.lock:
            sel = [m for m in self.messages if room is None or m['room'] == room]
            return [dict(m) for m in sel[-n:]] if n > 0 else []

    def unseen(self, room=None):
        """Records not pushed, not our own, and not yet shown by catch_up."""
        with self.lock:
            seen = self.state['seen']
            return [dict(m) for m in self.messages
                    if (room is None or m['room'] == room) and not m.get('pushed') and not m.get('own')
                    and m['seq'] > seen.get(m['room'], 0)]

    def mark_seen(self, rooms, upto=None):
        with self.lock:
            upto = self.state['seq'] if upto is None else upto
            for r in rooms:
                self.state['seen'][r] = max(self.state['seen'].get(r, 0), upto)

    def last_activity(self, room=None):
        """user id -> timestamp (ms) of their latest stored message."""
        with self.lock:
            out = {}
            for m in self.messages:
                if room is None or m['room'] == room:
                    out[m['sender']] = max(out.get(m['sender'], 0), m.get('ts') or 0)
            return out
