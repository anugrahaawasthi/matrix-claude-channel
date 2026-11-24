"""Turning chat messages into channel pushes: tag escaping, meta attributes and text layout.

Claude Code wraps each push as <channel source="..." key="value" ...>content</channel>. Chat text
is untrusted, so:
- content never contains anything that reads as an opening or closing channel tag (or a few other
  tag names a model treats specially): the "<" is replaced by "&lt;", also when lookalike
  brackets, whitespace or invisible characters are used to dodge a plain match;
- meta keys are fixed identifiers (Claude Code drops keys that are not [A-Za-z0-9_]+), and meta
  values are single-line, without quotes or angle brackets;
- in multi-message text (batches, history), every message line is indented with "    | ", so a
  message cannot forge the "[n] ..." header line of another message.
"""
import re
import time
import unicodedata

QUOTE = '    | '
META_KEY_RE = re.compile(r'^[A-Za-z0-9_]+$')

_INVISIBLE = '\\s\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0'
_OPENERS = '<\uff1c\ufe64\u2039\u3008\u27e8\u2329\u276e\u02c2'
_SLASHES = '/\uff0f\u2215\u2044\u29f8'
TAG_NAMES = ('system-reminder', 'function_results', 'function_calls', 'tool_result', 'tool_use', 'channel',
             'system', 'invoke', 'parameter', 'assistant', 'human', 'user')
_TAG_RE = re.compile(
    '[' + _OPENERS + '](?=[' + _INVISIBLE + ']*(?:[' + _SLASHES + '][' + _INVISIBLE + ']*)?(?:'
    + '|'.join(re.escape(t) for t in TAG_NAMES) + ')(?![A-Za-z0-9_-]))', re.IGNORECASE)


def neutral(text):
    """Make text safe to place inside a <channel> tag: nothing in it can open or close a tag."""
    text = str(text).replace('\x00', '')
    return _TAG_RE.sub('&lt;', text)


def meta_value(value, limit=300):
    """A single printable line without quotes or angle brackets, at most `limit` characters."""
    s = unicodedata.normalize('NFC', str(value))
    s = ''.join(ch if ch.isprintable() else ' ' for ch in s)
    s = s.replace('"', "'").replace('<', '\u2039').replace('>', '\u203a').replace('&', '+').replace('`', "'")
    s = re.sub(r'\s+', ' ', s).strip()
    if len(s) > limit:
        s = s[:limit - 1] + '\u2026'
    return s


def clean_meta(meta):
    out = {}
    for k, v in meta.items():
        if v is None or v == '' or v is False:
            continue
        assert META_KEY_RE.match(k), k
        out[k] = meta_value('true' if v is True else v)
    return out


def iso(ts_ms):
    try:
        return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(int(ts_ms) / 1000.0))
    except (TypeError, ValueError, OverflowError, OSError):
        return 'unknown-time'


def quote_block(text):
    lines = str(text).splitlines() or ['']
    return '\n'.join(QUOTE + line for line in lines)


def truncate(text, limit):
    text = text or ''
    if len(text) <= limit:
        return text, 0
    return text[:limit], len(text) - limit


def media_fields(m):
    """Header fields describing an attachment (for batches and history)."""
    if not m:
        return []
    out = ['attachment=%s' % meta_value(m.get('name') or 'file', 120).replace(' ', '_')]
    if m.get('path'):  # our own path (media_dir may not contain quotes): quoted when it has spaces
        out.append(('file="%s"' if ' ' in m['path'] else 'file=%s') % m['path'])
    if m.get('mime'):
        out.append('file_type=%s' % meta_value(m['mime'], 100).replace(' ', '_'))
    if isinstance(m.get('size'), int):
        out.append('file_size=%d' % m['size'])
    if m.get('error'):
        out.append('file_error="%s"' % meta_value(m['error'], 200))
    return out


def header(index, rec, room_label, role, late=False, extra=()):
    """One line, never starting with whitespace: "[n] time room=... sender=... ...". """
    parts = ['[%s]' % index, iso(rec.get('ts')), 'room=%s' % meta_value(rec['room'], 200).replace(' ', '_')]
    if room_label:
        parts.append('"%s"' % meta_value(room_label, 80))
    parts.append('sender=%s' % meta_value(rec['sender'], 200).replace(' ', '_'))
    if rec.get('sender_name'):
        parts.append('"%s"' % meta_value(rec['sender_name'], 80))
    parts.append('role=%s' % role)
    parts.append('event_id=%s' % meta_value(rec['event_id'], 200).replace(' ', '_'))
    if rec.get('msgtype') and rec['msgtype'] != 'm.text':
        parts.append('msgtype=%s' % meta_value(rec['msgtype'], 60).replace(' ', '_'))
    for flag in ('mention', 'dm'):
        if rec.get(flag):
            parts.append(flag)
    if late:
        parts.append('late')
    for k in ('reply_to', 'edit_of', 'thread'):
        if rec.get(k):
            parts.append('%s=%s' % (k, meta_value(rec[k], 200).replace(' ', '_')))
    parts.extend(media_fields(rec.get('media')))
    parts.extend(extra)
    return ' '.join(parts)


def message_text(rec, where='attribute'):
    """The text of one message; an attachment is only described here, its local path is in the
    file attribute (single push) or the file= field of the header line (batch, history)."""
    body = rec.get('body') or ''
    m = rec.get('media')
    if m:
        what = {'m.image': 'an image', 'm.video': 'a video', 'm.audio': 'an audio file'}.get(rec.get('msgtype'), 'a file')
        note = '(sent %s: %s; ' % (what, meta_value(m.get('name') or 'file', 120))
        if rec.get('own'):
            note += 'uploaded by you)'
        elif m.get('path'):
            note += 'saved locally, see the file %s)' % where
        else:
            note += 'not downloaded, see file_error)'
        body = (body + '\n' + note) if body else note
    return body
