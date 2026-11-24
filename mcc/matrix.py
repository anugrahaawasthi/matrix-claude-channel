"""A small Matrix Client-Server API client (urllib, standard library only).

Spec references are to the Client-Server API v1.19, https://spec.matrix.org/v1.19/client-server-api/
(anchors given per endpoint below).

Security notes:
- HTTPS uses ssl.create_default_context(): normal certificate and host name verification. A
  ca_file adds a private CA on top of the system store; verification is never disabled.
- The access token goes only in an "unredirected" Authorization header, and redirects are not
  followed automatically, so the token is never sent anywhere but the configured homeserver.
- Error messages carry the server's errcode/error and the request path, never headers.
"""
import http.client
import json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request

from . import VERSION

USER_AGENT = 'matrix-claude-channel/' + VERSION
CHUNK = 64 * 1024
MAX_JSON_BYTES = 64 * 1024 * 1024
LOOPBACK = ('localhost', '127.0.0.1', '::1')


class NetworkError(Exception):
    """The homeserver could not be reached or answered garbage: retry later."""


class MatrixError(Exception):
    """The homeserver answered with an HTTP error ("Standard error response",
    https://spec.matrix.org/v1.19/client-server-api/#standard-error-response)."""

    def __init__(self, status, errcode, message, retry_after=None, location=None, path=''):
        self.status = status
        self.errcode = errcode or ''
        self.message = message or ''
        self.retry_after = retry_after
        self.location = location
        self.path = path
        super().__init__('HTTP %s %s%s%s' % (status, self.errcode, ': ' + self.message if self.message else '',
                                             ' (%s)' % path if path else ''))

    @property
    def transient(self):
        return self.status >= 500 or self.status in (408, 429)


class MediaTooLarge(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects automatically: urllib would copy headers to the new location."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError carrying the 3xx response


def q(component):
    return urllib.parse.quote(str(component), safe='')


def _describe(exc):
    if isinstance(exc, urllib.error.URLError) and not isinstance(exc, urllib.error.HTTPError):
        exc = exc.reason if isinstance(exc.reason, BaseException) else exc
    if isinstance(exc, ssl.SSLCertVerificationError):
        return 'TLS certificate verification failed: %s' % (exc.verify_message or exc)
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return 'timed out'
    text = str(exc) or exc.__class__.__name__
    return text if exc.__class__.__name__ in text else '%s: %s' % (exc.__class__.__name__, text)


def _retry_after(headers, body):
    # Rate limiting: Retry-After header (preferred since v1.10) or the deprecated retry_after_ms.
    # https://spec.matrix.org/v1.19/client-server-api/#rate-limiting
    value = headers.get('Retry-After') if headers else None
    if value:
        try:
            return max(0.0, float(value))
        except ValueError:
            pass
    ms = body.get('retry_after_ms') if isinstance(body, dict) else None
    if isinstance(ms, (int, float)) and not isinstance(ms, bool):
        return max(0.0, ms / 1000.0)
    return None


class Client:
    def __init__(self, homeserver, token_source, ca_file=None, timeout=30):
        """token_source: a callable returning the current access token (re-read on demand)."""
        self.base = homeserver.rstrip('/')
        self.token_source = token_source
        self.timeout = timeout
        ctx = ssl.create_default_context()
        if ca_file:
            ctx.load_verify_locations(cafile=ca_file)
        self.ssl_context = ctx
        self.opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), _NoRedirect())

    # --- plumbing ---------------------------------------------------------------------------------

    def _url(self, path, query=None):
        url = self.base + path
        if query:
            items = [(k, v) for k, v in query.items() if v is not None]
            if items:
                url += '?' + urllib.parse.urlencode(items, doseq=True)
        return url

    def _open(self, method, url, data=None, headers=None, auth=True, timeout=None):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header('User-Agent', USER_AGENT)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        if auth:
            req.add_unredirected_header('Authorization', 'Bearer ' + self.token_source())
        path = urllib.parse.urlsplit(url).path
        try:
            return self.opener.open(req, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as e:
            raise self._http_error(e, path)
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as e:
            raise NetworkError('%s %s: %s' % (method, path, _describe(e)))

    @staticmethod
    def _http_error(e, path):
        try:
            raw = e.read(65536)
        except Exception:
            raw = b''
        finally:
            try:
                e.close()
            except Exception:
                pass
        try:
            body = json.loads(raw.decode('utf-8')) if raw else {}
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        return MatrixError(e.code, body.get('errcode'), str(body.get('error') or '')[:300],
                           _retry_after(e.headers, body), e.headers.get('Location') if e.headers else None, path)

    def request(self, method, path, query=None, body=None, timeout=None, auth=True):
        """JSON request; returns the decoded JSON object."""
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        url = self._url(path, query)
        resp = self._open(method, url, data, headers, auth, timeout)
        try:
            raw = resp.read(MAX_JSON_BYTES + 1)
        except (OSError, http.client.HTTPException) as e:
            raise NetworkError('%s %s: %s' % (method, path, _describe(e)))
        finally:
            resp.close()
        if len(raw) > MAX_JSON_BYTES:
            raise NetworkError('%s %s: response too large' % (method, path))
        try:
            obj = json.loads(raw.decode('utf-8')) if raw else {}
        except ValueError:
            raise NetworkError('%s %s: the server did not answer with JSON' % (method, path))
        if not isinstance(obj, dict):
            raise NetworkError('%s %s: unexpected JSON' % (method, path))
        return obj

    # --- endpoints --------------------------------------------------------------------------------

    def login_password(self, user, password, device_name):
        # POST /_matrix/client/v3/login, m.login.password with an m.id.user identifier.
        # https://spec.matrix.org/v1.19/client-server-api/#post_matrixclientv3login
        return self.request('POST', '/_matrix/client/v3/login', body={
            'type': 'm.login.password',
            'identifier': {'type': 'm.id.user', 'user': user},
            'password': password,
            'initial_device_display_name': device_name}, auth=False)

    def whoami(self):
        # https://spec.matrix.org/v1.19/client-server-api/#get_matrixclientv3accountwhoami
        return self.request('GET', '/_matrix/client/v3/account/whoami')

    def displayname(self, user_id):
        # https://spec.matrix.org/v1.19/client-server-api/#get_matrixclientv3profileuseridkeyname
        r = self.request('GET', '/_matrix/client/v3/profile/%s/displayname' % q(user_id))
        name = r.get('displayname')
        return name if isinstance(name, str) else None

    def resolve_alias(self, alias):
        # https://spec.matrix.org/v1.19/client-server-api/#get_matrixclientv3directoryroomroomalias
        return self.request('GET', '/_matrix/client/v3/directory/room/%s' % q(alias)).get('room_id')

    def join(self, room_id_or_alias):
        # Joining an already joined room is harmless; an alias is resolved by the server.
        # https://spec.matrix.org/v1.19/client-server-api/#post_matrixclientv3joinroomidoralias
        return self.request('POST', '/_matrix/client/v3/join/%s' % q(room_id_or_alias), body={}).get('room_id')

    def joined_rooms(self):
        # https://spec.matrix.org/v1.19/client-server-api/#get_matrixclientv3joined_rooms
        rooms = self.request('GET', '/_matrix/client/v3/joined_rooms').get('joined_rooms')
        return rooms if isinstance(rooms, list) else []

    def sync(self, since, filter_json, timeout_ms, set_presence=None):
        # Long-polling /sync with `since` = the previous next_batch and an inline JSON filter
        # (a filter value starting with "{" is a filter object, not a filter id).
        # https://spec.matrix.org/v1.19/client-server-api/#syncing
        # https://spec.matrix.org/v1.19/client-server-api/#get_matrixclientv3sync
        query = {'filter': filter_json, 'timeout': str(int(timeout_ms))}
        if since:
            query['since'] = since
        if set_presence and set_presence != 'online':
            query['set_presence'] = set_presence
        return self.request('GET', '/_matrix/client/v3/sync', query, timeout=self.timeout + timeout_ms / 1000.0)

    def messages(self, room_id, from_token=None, to_token=None, direction='b', limit=100, filter_json=None):
        # /messages accepts /sync's prev_batch and next_batch tokens as `from` and `to`, so a gap left
        # by a limited timeline is filled with from=prev_batch, to=<the previous since>, dir=b.
        # Keep paginating until `end` is absent: an empty chunk does not mean the end.
        # https://spec.matrix.org/v1.19/client-server-api/#get_matrixclientv3roomsroomidmessages
        query = {'dir': direction, 'limit': str(int(limit)), 'from': from_token, 'to': to_token,
                 'filter': filter_json}
        return self.request('GET', '/_matrix/client/v3/rooms/%s/messages' % q(room_id), query)

    def send_event(self, room_id, event_type, txn_id, content):
        # PUT with a client transaction id: a retransmission with the same txnId is idempotent.
        # https://spec.matrix.org/v1.19/client-server-api/#put_matrixclientv3roomsroomidsendeventtypetxnid
        # https://spec.matrix.org/v1.19/client-server-api/#transaction-identifiers
        r = self.request('PUT', '/_matrix/client/v3/rooms/%s/send/%s/%s' % (q(room_id), q(event_type), q(txn_id)),
                         body=content)
        eid = r.get('event_id')
        if not isinstance(eid, str):
            raise NetworkError('the server did not return an event id')
        return eid

    def receipt(self, room_id, event_id, receipt_type='m.read'):
        # https://spec.matrix.org/v1.19/client-server-api/#post_matrixclientv3roomsroomidreceiptreceipttypeeventid
        return self.request('POST', '/_matrix/client/v3/rooms/%s/receipt/%s/%s'
                            % (q(room_id), q(receipt_type), q(event_id)), body={})

    def joined_members(self, room_id):
        # https://spec.matrix.org/v1.19/client-server-api/#get_matrixclientv3roomsroomidjoined_members
        joined = self.request('GET', '/_matrix/client/v3/rooms/%s/joined_members' % q(room_id)).get('joined')
        return joined if isinstance(joined, dict) else {}

    def presence(self, user_id):
        # https://spec.matrix.org/v1.19/client-server-api/#get_matrixclientv3presenceuseridstatus
        return self.request('GET', '/_matrix/client/v3/presence/%s/status' % q(user_id))

    def media_config(self):
        # https://spec.matrix.org/v1.19/client-server-api/#get_matrixclientv1mediaconfig
        return self.request('GET', '/_matrix/client/v1/media/config')

    def upload(self, fileobj, size, content_type, filename):
        # POST /_matrix/media/v3/upload?filename=...; returns the mxc:// content URI.
        # https://spec.matrix.org/v1.19/client-server-api/#post_matrixmediav3upload
        url = self._url('/_matrix/media/v3/upload', {'filename': filename})
        resp = self._open('POST', url, data=fileobj,
                          headers={'Content-Type': content_type, 'Content-Length': str(size)},
                          timeout=max(self.timeout, 120))
        try:
            obj = json.loads(resp.read(65536).decode('utf-8'))
        except (ValueError, OSError, http.client.HTTPException):
            raise NetworkError('upload: the server did not answer with JSON')
        finally:
            resp.close()
        uri = obj.get('content_uri') if isinstance(obj, dict) else None
        if not isinstance(uri, str) or not uri.startswith('mxc://'):
            raise NetworkError('upload: no content_uri in the answer')
        return uri

    def download(self, server_name, media_id, fileobj, max_bytes):
        """Stream authenticated media into fileobj; returns (content_type, size).

        GET /_matrix/client/v1/media/download/{serverName}/{mediaId} (authenticated media, v1.11).
        https://spec.matrix.org/v1.19/client-server-api/#get_matrixclientv1mediadownloadservernamemediaid
        The server may answer 307/308 with a Location; such a redirect is followed (at most 3 hops,
        https only, or http on loopback) WITHOUT the Authorization header.
        Raises MediaTooLarge as soon as the content exceeds max_bytes.
        """
        url = self._url('/_matrix/client/v1/media/download/%s/%s' % (q(server_name), q(media_id)))
        auth = True
        resp = None
        for _ in range(4):
            try:
                resp = self._open('GET', url, auth=auth, timeout=max(self.timeout, 60))
                break
            except MatrixError as e:
                if e.status not in (301, 302, 303, 307, 308) or not e.location:
                    raise
                new = urllib.parse.urljoin(url, e.location)
                parts = urllib.parse.urlsplit(new)
                if not (parts.scheme == 'https' or (parts.scheme == 'http' and parts.hostname in LOOPBACK)):
                    raise NetworkError('media download: refusing a redirect to a non-https location')
                url, auth = new, False
        if resp is None:
            raise NetworkError('media download: too many redirects')
        try:
            length = resp.headers.get('Content-Length')
            if length and length.isdigit() and int(length) > max_bytes:
                raise MediaTooLarge(int(length))
            total = 0
            while True:
                chunk = resp.read(CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise MediaTooLarge(total)
                fileobj.write(chunk)
            ctype = (resp.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower() or None
            return ctype, total
        except (OSError, http.client.HTTPException) as e:
            raise NetworkError('media download: %s' % _describe(e))
        finally:
            resp.close()
