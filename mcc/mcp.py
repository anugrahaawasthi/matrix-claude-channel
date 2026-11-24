"""MCP over stdio (JSON-RPC 2.0, one message per line) declaring the Claude Code channel capability.

Channel contract (https://code.claude.com/docs/en/channels-reference):
- capabilities.experimental["claude/channel"] = {} registers the notification listener;
- a push is the notification "notifications/claude/channel" with params {content, meta}; each meta
  key becomes an attribute of the <channel> tag and must be [A-Za-z0-9_]+;
- the server's `instructions` are given to Claude as context when it connects.
Protocol revision 2026-07-28 cannot carry channel messages, so it is never negotiated: a client
asking for it gets 2025-06-18, and its `server/discover` probe gets "method not found", which makes
Claude Code fall back to the earlier `initialize` handshake.
Permission relay (claude/channel/permission) is not declared.
"""
import json
import sys
import threading
import traceback

from . import NAME, VERSION
from .bridge import OutputClosed, ToolError
from .log import log

PROTOCOLS = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')
FALLBACK = '2025-06-18'

_room = {'type': 'string', 'description': 'Room id (!...), alias (#name:server) or label from the configuration; '
                                          'use the room attribute of the message you answer. Default: the default room.'}
TOOLS = [
    {'name': 'send',
     'description': 'Send a message to a bridged Matrix room. Plain text by default; markdown=true also sends it '
                    'as formatted (HTML) text. reply_to makes it a reply; mentions notifies people.',
     'inputSchema': {'type': 'object', 'properties': {
         'text': {'type': 'string', 'description': 'The message'},
         'room': _room,
         'reply_to': {'type': 'string', 'description': 'Event id ($...) of the message this answers'},
         'mentions': {'type': 'array', 'items': {'type': 'string'},
                      'description': 'User ids (@name:server) or display names to mention'},
         'markdown': {'type': 'boolean', 'description': 'Treat text as Markdown and send the formatted body too'}},
         'required': ['text']}},
    {'name': 'send_file',
     'description': 'Upload a local file (size-capped) and post it to a bridged room, with an optional caption. '
                    'Images, video and audio are sent as such; anything else as a file.',
     'inputSchema': {'type': 'object', 'properties': {
         'path': {'type': 'string', 'description': 'Local file path'},
         'room': _room,
         'caption': {'type': 'string', 'description': 'Optional caption'},
         'reply_to': {'type': 'string', 'description': 'Event id ($...) of the message this answers'}},
         'required': ['path']}},
    {'name': 'history',
     'description': 'Recent messages, including ones that were not pushed to you (e.g. not mentioning you). '
                    'With event_id: that one message in full, fetching its attachment if needed.',
     'inputSchema': {'type': 'object', 'properties': {
         'n': {'type': 'integer', 'description': 'How many messages (1-200, default 20)'},
         'room': {'type': 'string', 'description': 'Limit to this room (id, alias or label); default: all rooms'},
         'event_id': {'type': 'string', 'description': 'Show only this message, in full'}}}},
    {'name': 'catch_up',
     'description': 'Summary of everything you have not seen yet (messages not pushed to you since your last '
                    'catch_up): counts per room and sender, then the messages. Marks them as seen.',
     'inputSchema': {'type': 'object', 'properties': {
         'room': {'type': 'string', 'description': 'Limit to this room; default: all rooms'},
         'max': {'type': 'integer', 'description': 'Show at most this many messages (1-200, default 50)'}}}},
    {'name': 'presence',
     'description': 'Room members, who is online (when the homeserver shares presence) and when each last wrote; '
                    'also this bridge\'s own connection state.',
     'inputSchema': {'type': 'object', 'properties': {
         'room': {'type': 'string', 'description': 'Limit to this room; default: all rooms'}}}},
]


class McpServer:
    def __init__(self, bridge=None, error=None, push=False, stdin=None, stdout=None):
        self.bridge = bridge
        self.error = error
        self.push = push
        self.stdin = stdin or sys.stdin
        self.stdout = stdout or sys.stdout
        self.lock = threading.Lock()
        self.closed = False
        if bridge is not None:
            bridge.emit = self.emit

    def write(self, obj):
        line = json.dumps(obj, ensure_ascii=True)  # ASCII: safe whatever the pipe's encoding
        with self.lock:
            if self.closed:
                raise OutputClosed()
            try:
                self.stdout.write(line + '\n')
                self.stdout.flush()
            except (OSError, ValueError):
                self.closed = True
                raise OutputClosed()

    def emit(self, content, meta):
        self.write({'jsonrpc': '2.0', 'method': 'notifications/claude/channel',
                    'params': {'content': content, 'meta': meta}})

    def instructions(self):
        if self.bridge is not None:
            return self.bridge.instructions()
        return ('The Matrix channel bridge is not running: %s. Its tools report this error until the configuration '
                'is fixed and the session restarted.' % self.error)

    def _tool(self, rid, name, args):
        try:
            if self.bridge is None:
                raise ToolError('the Matrix bridge is not running: %s' % self.error)
            text, err = self.bridge.call_tool(name, args if isinstance(args, dict) else {}), False
        except ToolError as e:
            text, err = str(e), True
        except OutputClosed:
            return
        except Exception as e:  # report, never crash the server
            log('tool %s failed:' % name, traceback.format_exc())
            text, err = 'error: %r' % (e,), True
        try:
            self.write({'jsonrpc': '2.0', 'id': rid,
                        'result': {'content': [{'type': 'text', 'text': text}], 'isError': err}})
        except OutputClosed:
            pass

    def _initialized(self):
        if self.bridge is None:
            if self.push:
                self._notice('The Matrix channel bridge is not running: %s' % self.error, 'fatal')
            return
        if not self.bridge.primary and self.push:
            self._notice('Another process already bridges this Matrix account with the same state_dir, so this '
                         'session gets no pushes; send and send_file still work.', 'second_instance')
        self.bridge.start()

    def _notice(self, text, event):
        try:
            self.emit(text, {'kind': 'notice', 'event': event})
        except OutputClosed:
            pass

    def serve(self):
        try:
            for raw in self.stdin:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    self.write({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'parse error'}})
                    continue
                if not isinstance(msg, dict) or not isinstance(msg.get('method'), str):
                    continue  # a response to something we never asked, or junk
                method, rid = msg['method'], msg.get('id')
                params = msg.get('params') if isinstance(msg.get('params'), dict) else {}
                if rid is None:  # a notification
                    if method == 'notifications/initialized':
                        self._initialized()
                    continue
                if method == 'initialize':
                    asked = params.get('protocolVersion')
                    self.write({'jsonrpc': '2.0', 'id': rid, 'result': {
                        'protocolVersion': asked if asked in PROTOCOLS else FALLBACK,
                        'capabilities': {'experimental': {'claude/channel': {}}, 'tools': {}},
                        'serverInfo': {'name': NAME, 'version': VERSION},
                        'instructions': self.instructions()}})
                elif method == 'ping':
                    self.write({'jsonrpc': '2.0', 'id': rid, 'result': {}})
                elif method == 'tools/list':
                    self.write({'jsonrpc': '2.0', 'id': rid, 'result': {'tools': TOOLS}})
                elif method == 'tools/call':
                    threading.Thread(target=self._tool, args=(rid, params.get('name'), params.get('arguments') or {}),
                                     daemon=True).start()
                else:
                    self.write({'jsonrpc': '2.0', 'id': rid,
                                'error': {'code': -32601, 'message': 'method not found: %s' % method}})
        except OutputClosed:
            pass
        finally:
            if self.bridge is not None:
                self.bridge.shutdown()
        return 0
