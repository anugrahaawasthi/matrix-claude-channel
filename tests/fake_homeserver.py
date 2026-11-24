"""A fake Matrix homeserver for the tests: http.server on 127.0.0.1, all in memory, no network.

It implements just enough of the Client-Server API for the bridge: login, whoami, profile, join,
directory, joined_rooms, joined_members, presence, /sync (long-poll, inline filter with timeline
limit and types, limited timelines with prev_batch), /messages (from/to/dir/limit/filter), send
(with transaction-id idempotency), receipts, media config, upload and authenticated download.

Stream tokens are "s<N>": the position after the N-th event. Faults can be injected: `down`
(connections are closed without an answer), `fail` (a list of HTTP statuses for the next
requests), `redirect_media`, `omit_length`.
"""
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeHomeserver:
    def __init__(self, server_name='example.test', tls_context=None):
        self.server_name = server_name
        self.cond = threading.Condition()
        self.tokens = {}
        self.passwords = {}
        self.displaynames = {}
        self.rooms = {}
        self.aliases = {}
        self.events = []
        self.pos = 0
        self.media = {}
        self.txns = {}
        self.presence = {}
        self.presence_pos = {}
        self.direct = {}
        self.receipts = []
        self.requests = []
        self.down = False
        self.fail = []
        self.fail_path = None
        self.retry_after = None
        self.upload_limit = 10 * 1024 * 1024
        self.redirect_media = False
        self.redirect_saw_auth = None
        self.omit_length = False
        self.lie_length = None
        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        self.httpd.daemon_threads = True
        self.httpd.fake = self
        if tls_context is not None:
            self.httpd.socket = tls_context.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        self.url = '%s://127.0.0.1:%d' % ('https' if tls_context else 'http', self.port)
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    # --- set-up helpers for tests -------------------------------------------------------------------

    def add_user(self, uid, token=None, password=None, displayname=None):
        with self.cond:
            if token:
                self.tokens[token] = uid
            if password:
                self.passwords[uid] = password
            if displayname:
                self.displaynames[uid] = displayname

    def create_room(self, room_id, creator, members=(), name=None, alias=None, invite_only=True, ts=None):
        with self.cond:
            self.rooms[room_id] = {'members': {}, 'invite_only': invite_only}
            if alias:
                self.aliases[alias] = room_id
        for uid in (creator,) + tuple(members):
            self._member(room_id, uid, 'join', uid, ts=ts)
        if name:
            self.post(room_id, creator, etype='m.room.name', content={'name': name}, state_key='', ts=ts)
        return room_id

    def _member(self, room_id, uid, membership, sender, direct=False, ts=None):
        content = {'membership': membership}
        if self.displaynames.get(uid):
            content['displayname'] = self.displaynames[uid]
        if direct:
            content['is_direct'] = True
        with self.cond:
            self.rooms[room_id]['members'][uid] = membership
        return self.post(room_id, sender, etype='m.room.member', content=content, state_key=uid, ts=ts)

    def invite(self, room_id, sender, target, direct=False):
        return self._member(room_id, target, 'invite', sender, direct)

    def kick(self, room_id, sender, target):
        return self._member(room_id, target, 'leave', sender)

    def post(self, room_id, sender, body=None, content=None, ts=None, msgtype='m.text', etype='m.room.message',
             state_key=None, txn=None):
        if content is None:
            content = {'msgtype': msgtype, 'body': body}
        with self.cond:
            self.pos += 1
            ev = {'_pos': self.pos, 'room_id': room_id, 'type': etype, 'sender': sender, 'content': content,
                  'event_id': '$ev%04d_x-Y' % self.pos,
                  'origin_server_ts': int(ts if ts is not None else time.time() * 1000)}
            if state_key is not None:
                ev['state_key'] = state_key
            if txn:
                ev['_txn'] = txn
            self.events.append(ev)
            self.cond.notify_all()
            return ev['event_id']

    def set_presence(self, uid, presence, last_active_ago=None, currently_active=None):
        c = {'presence': presence}
        if last_active_ago is not None:
            c['last_active_ago'] = last_active_ago
        if currently_active is not None:
            c['currently_active'] = currently_active
        with self.cond:
            self.pos += 1
            self.presence[uid] = c
            self.presence_pos[uid] = self.pos
            self.cond.notify_all()

    def add_media(self, data, ctype='application/octet-stream', filename=None):
        with self.cond:
            mid = 'm%04dAbc_-' % (len(self.media) + 1)
            self.media[mid] = (ctype, data, filename)
        return 'mxc://%s/%s' % (self.server_name, mid)

    def calls(self, part, method=None):
        with self.cond:
            return [r for r in self.requests if part in r['path'] and (method is None or r['method'] == method)]

    def room_events(self, room_id, etype='m.room.message'):
        with self.cond:
            return [e for e in self.events if e['room_id'] == room_id and e['type'] == etype]

    # --- API ----------------------------------------------------------------------------------------

    @staticmethod
    def _client_event(e, with_room=False, for_uid=None):
        out = {k: v for k, v in e.items() if not k.startswith('_') and (with_room or k != 'room_id')}
        out['unsigned'] = {'age': max(0, int(time.time() * 1000) - e['origin_server_ts'])}
        if e.get('_txn') and for_uid == e['sender']:
            out['unsigned']['transaction_id'] = e['_txn']
        return out

    def _has_news(self, uid, n):
        for e in self.events:
            if e['_pos'] > n and self.rooms.get(e['room_id'], {}).get('members', {}).get(uid) in ('join', 'invite', 'leave'):
                return True
        return any(p > n for p in self.presence_pos.values())

    def sync(self, uid, q):
        since = q.get('since')
        n = int(since[1:]) if since else None
        filt = json.loads(q['filter']) if q.get('filter', '').startswith('{') else {}
        tlf = filt.get('room', {}).get('timeline', {})
        limit = tlf.get('limit', 10)
        types = tlf.get('types')
        deadline = time.time() + int(q.get('timeout', '0')) / 1000.0
        with self.cond:
            while n is not None and not self._has_news(uid, n) and time.time() < deadline and not self.down:
                self.cond.wait(0.05)
            if self.down:
                return None
            join, invite, leave = {}, {}, {}
            for rid, room in self.rooms.items():
                mem = room['members'].get(uid)
                evs = [e for e in self.events if e['room_id'] == rid]
                new = [e for e in evs if n is None or e['_pos'] > n]
                if mem == 'join':
                    if n is not None and not new:
                        continue
                    my_join = [e for e in evs if e['type'] == 'm.room.member' and e.get('state_key') == uid]
                    newly = n is None or bool(my_join and my_join[-1]['_pos'] > n)
                    # Like Synapse: a room joined since `since` comes with its recent timeline.
                    tl = [e for e in (evs if newly else new) if types is None or e['type'] in types]
                    shown = tl[-limit:] if limit else []
                    state = []
                    if newly:
                        for u in room['members']:
                            m = [e for e in evs if e['type'] == 'm.room.member' and e.get('state_key') == u]
                            if m:
                                state.append(self._client_event(m[-1]))
                        nm = [e for e in evs if e['type'] == 'm.room.name']
                        if nm:
                            state.append(self._client_event(nm[-1]))
                    join[rid] = {
                        'timeline': {'events': [self._client_event(e, for_uid=uid) for e in shown],
                                     'limited': len(tl) > len(shown),
                                     'prev_batch': 's%d' % ((shown[0]['_pos'] - 1) if shown else self.pos)},
                        'state': {'events': state},
                        'summary': {'m.joined_member_count': sum(1 for v in room['members'].values() if v == 'join')}}
                elif mem == 'invite':
                    inv = [e for e in evs if e['type'] == 'm.room.member' and e.get('state_key') == uid]
                    if inv and (n is None or inv[-1]['_pos'] > n):
                        invite[rid] = {'invite_state': {'events': [
                            {k: inv[-1][k] for k in ('type', 'state_key', 'sender', 'content')}]}}
                elif mem == 'leave':
                    lv = [e for e in evs if e['type'] == 'm.room.member' and e.get('state_key') == uid]
                    if lv and n is not None and lv[-1]['_pos'] > n:
                        leave[rid] = {'timeline': {'events': [self._client_event(lv[-1])]}}
            pres = [{'type': 'm.presence', 'sender': u, 'content': c} for u, c in self.presence.items()
                    if n is None or self.presence_pos[u] > n]
            ad = []
            if uid in self.direct:
                ad.append({'type': 'm.direct', 'content': self.direct[uid]})
            return {'next_batch': 's%d' % self.pos, 'rooms': {'join': join, 'invite': invite, 'leave': leave},
                    'presence': {'events': pres}, 'account_data': {'events': ad}}

    def messages(self, uid, rid, q):
        room = self.rooms.get(rid)
        if not room or room['members'].get(uid) != 'join':
            return 403, {'errcode': 'M_FORBIDDEN', 'error': 'not in room'}
        filt = json.loads(q['filter']) if q.get('filter') else {}
        types = filt.get('types')
        limit = int(q.get('limit', '10'))
        frm, to = q.get('from'), q.get('to')
        with self.cond:
            evs = [e for e in self.events if e['room_id'] == rid and (types is None or e['type'] in types)]
            if q.get('dir') == 'b':
                start = int(frm[1:]) if frm else self.pos
                stop = int(to[1:]) if to else 0
                cand = [e for e in reversed(evs) if stop < e['_pos'] <= start]
            else:
                start = int(frm[1:]) if frm else 0
                stop = int(to[1:]) if to else self.pos
                cand = [e for e in evs if start < e['_pos'] <= stop]
            chunk = cand[:limit]
            out = {'start': frm or 's%d' % self.pos, 'chunk': [self._client_event(e, True, uid) for e in chunk]}
            if len(cand) > len(chunk):
                out['end'] = 's%d' % ((chunk[-1]['_pos'] - 1) if q.get('dir') == 'b' else chunk[-1]['_pos'])
            return 200, out


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self._handle('GET')

    def do_POST(self):
        self._handle('POST')

    def do_PUT(self):
        self._handle('PUT')

    def _json(self, status, obj, headers=None):
        data = json.dumps(obj).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _handle(self, method):
        fake = self.server.fake
        split = urllib.parse.urlsplit(self.path)
        parts = [urllib.parse.unquote(p) for p in split.path.split('/')]
        path = '/'.join(parts)
        q = dict(urllib.parse.parse_qsl(split.query))
        length = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(length) if length else b''
        auth = self.headers.get('Authorization') or ''
        with fake.cond:
            fake.requests.append({'method': method, 'path': path, 'query': q, 'auth': bool(auth),
                                  'headers': {k: v for k, v in self.headers.items() if k.lower() != 'authorization'},
                                  'body': raw if len(raw) < 4096 else raw[:4096]})
            down = fake.down
            status = None
            if fake.fail and (fake.fail_path is None or fake.fail_path in path):
                status = fake.fail.pop(0)
        if down:
            self.close_connection = True
            return  # no answer at all: the client sees the connection drop
        if status:
            hdr = {'Retry-After': str(fake.retry_after)} if (status == 429 and fake.retry_after is not None) else {}
            return self._json(status, {'errcode': 'M_LIMIT_EXCEEDED' if status == 429 else 'M_UNKNOWN',
                                       'error': 'injected failure'}, hdr)
        if path.startswith('/_fake/redirected/'):
            fake.redirect_saw_auth = bool(auth)
            return self._media(parts[-1], redirected=True)
        try:
            body = json.loads(raw.decode('utf-8')) if raw and self.headers.get('Content-Type') == 'application/json' else {}
        except ValueError:
            return self._json(400, {'errcode': 'M_NOT_JSON', 'error': 'bad json'})
        if path == '/_matrix/client/v3/login' and method == 'POST':
            user = (body.get('identifier') or {}).get('user') or ''
            if not user.startswith('@'):
                user = '@%s:%s' % (user, fake.server_name)
            if fake.passwords.get(user) != body.get('password'):
                return self._json(403, {'errcode': 'M_FORBIDDEN', 'error': 'Invalid password'})
            token = 'tok_%s_%d' % (user[1:].split(':')[0], len(fake.tokens) + 1)
            fake.tokens[token] = user
            return self._json(200, {'access_token': token, 'user_id': user, 'device_id': 'DEV%d' % len(fake.tokens)})
        if not auth.startswith('Bearer '):
            return self._json(401, {'errcode': 'M_MISSING_TOKEN', 'error': 'Missing access token'})
        uid = fake.tokens.get(auth[7:])
        if not uid:
            return self._json(401, {'errcode': 'M_UNKNOWN_TOKEN', 'error': 'Unrecognised access token'})
        return self._route(fake, method, parts, path, q, body, raw, uid)

    def _route(self, fake, method, parts, path, q, body, raw, uid):
        p = parts[1:]  # drop the empty first element
        if path == '/_matrix/client/v3/account/whoami':
            return self._json(200, {'user_id': uid, 'device_id': 'DEV'})
        if p[:4] == ['_matrix', 'client', 'v3', 'profile'] and p[-1] == 'displayname':
            name = fake.displaynames.get(p[4])
            return self._json(200, {'displayname': name}) if name else self._json(404, {'errcode': 'M_NOT_FOUND'})
        if p[:4] == ['_matrix', 'client', 'v3', 'join'] and method == 'POST':
            target = p[4]
            rid = fake.aliases.get(target, target) if target.startswith('#') else target
            room = fake.rooms.get(rid)
            if not room:
                return self._json(404, {'errcode': 'M_NOT_FOUND', 'error': 'No such room'})
            mem = room['members'].get(uid)
            if mem != 'join':
                if room['invite_only'] and mem != 'invite':
                    return self._json(403, {'errcode': 'M_FORBIDDEN', 'error': 'You are not invited to this room.'})
                fake._member(rid, uid, 'join', uid)
            return self._json(200, {'room_id': rid})
        if p[:4] == ['_matrix', 'client', 'v3', 'directory'] and len(p) == 6:
            rid = fake.aliases.get(p[5])
            return self._json(200, {'room_id': rid, 'servers': [fake.server_name]}) if rid else \
                self._json(404, {'errcode': 'M_NOT_FOUND', 'error': 'Room alias not found'})
        if path == '/_matrix/client/v3/joined_rooms':
            return self._json(200, {'joined_rooms': [r for r, v in fake.rooms.items() if v['members'].get(uid) == 'join']})
        if path == '/_matrix/client/v3/sync':
            r = fake.sync(uid, q)
            if r is None:
                self.close_connection = True
                return
            return self._json(200, r)
        if p[:4] == ['_matrix', 'client', 'v3', 'rooms'] and len(p) >= 6:
            rid, what = p[4], p[5]
            room = fake.rooms.get(rid)
            if what == 'messages':
                status, out = fake.messages(uid, rid, q)
                return self._json(status, out)
            if what == 'joined_members':
                if not room or room['members'].get(uid) != 'join':
                    return self._json(403, {'errcode': 'M_FORBIDDEN'})
                return self._json(200, {'joined': {u: {'display_name': fake.displaynames.get(u)}
                                                   for u, m in room['members'].items() if m == 'join'}})
            if what == 'send' and method == 'PUT':
                if not room or room['members'].get(uid) != 'join':
                    return self._json(403, {'errcode': 'M_FORBIDDEN', 'error': 'not in room'})
                key = (uid, path)
                with fake.cond:
                    if key in fake.txns:
                        return self._json(200, {'event_id': fake.txns[key]})
                eid = fake.post(rid, uid, content=body, etype=p[6], txn=p[7])
                with fake.cond:
                    fake.txns[key] = eid
                return self._json(200, {'event_id': eid})
            if what == 'receipt' and method == 'POST':
                with fake.cond:
                    fake.receipts.append((uid, rid, p[6], p[7]))
                return self._json(200, {})
        if p[:4] == ['_matrix', 'client', 'v3', 'presence'] and p[-1] == 'status':
            c = fake.presence.get(p[4])
            return self._json(200, c) if c else self._json(404, {'errcode': 'M_NOT_FOUND'})
        if path == '/_matrix/client/v1/media/config':
            return self._json(200, {'m.upload.size': fake.upload_limit})
        if path == '/_matrix/media/v3/upload' and method == 'POST':
            if len(raw) > fake.upload_limit:
                return self._json(413, {'errcode': 'M_TOO_LARGE', 'error': 'too large'})
            uri = fake.add_media(raw, self.headers.get('Content-Type') or 'application/octet-stream', q.get('filename'))
            return self._json(200, {'content_uri': uri})
        if p[:5] == ['_matrix', 'client', 'v1', 'media', 'download'] and len(p) >= 7:
            if p[5] != fake.server_name or p[6] not in fake.media:
                return self._json(404, {'errcode': 'M_NOT_FOUND'})
            if fake.redirect_media:
                self.send_response(307)
                self.send_header('Location', '/_fake/redirected/%s' % p[6])
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            return self._media(p[6])
        return self._json(404, {'errcode': 'M_UNRECOGNIZED', 'error': 'Unrecognized request: %s' % path})

    def _media(self, mid, redirected=False):
        fake = self.server.fake
        ctype, data, filename = fake.media[mid]
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Disposition', 'attachment; filename="%s"' % (filename or 'file'))
        if fake.lie_length is not None:
            self.send_header('Content-Length', str(fake.lie_length))
        elif not fake.omit_length:
            self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:
            pass
        self.close_connection = True
