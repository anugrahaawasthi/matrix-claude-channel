"""Media helpers: mxc:// parsing, safe local file names, image dimensions, msgtype choice."""
import hashlib
import mimetypes
import os
import re
import struct
import time
import unicodedata

# mxc://<server-name>/<media-id>; the media id is [A-Za-z0-9_-]+ only.
# https://spec.matrix.org/v1.19/client-server-api/#matrix-content-mxc-uris
MXC_RE = re.compile(r'^mxc://((?:[A-Za-z0-9.\-]+|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?)/([A-Za-z0-9_-]+)$')
MEDIA_MSGTYPES = ('m.image', 'm.file', 'm.audio', 'm.video')


def parse_mxc(uri):
    m = MXC_RE.match(uri or '') if isinstance(uri, str) else None
    if not m:
        raise ValueError('not a valid mxc:// URI')
    return m.group(1), m.group(2)


def safe_filename(name, mime=None, max_len=80):
    """A file name made of [A-Za-z0-9._-] only: no directories, no leading dot or dash."""
    name = str(name or '').replace('\\', '/').split('/')[-1]
    name = unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode('ascii')
    name = re.sub(r'[^A-Za-z0-9._-]+', '_', name)
    name = re.sub(r'_{2,}', '_', re.sub(r'\.{2,}', '.', name)).strip('._-')
    stem, ext = os.path.splitext(name)
    if not re.match(r'^\.[A-Za-z0-9]{1,10}$', ext or ''):
        stem, ext = name, ''
    if not ext and mime:
        ext = mimetypes.guess_extension(mime.split(';')[0].strip()) or ''
        if ext == '.jpe':
            ext = '.jpg'
    stem = stem[:max(1, max_len - len(ext))].strip('._-') or 'file'
    return stem + ext


def stored_name(event_id, ts_ms, name, mime=None):
    """<UTC time>-<8 hex of the event id>-<safe name>, e.g. 20261123-100405-1a2b3c4d-cat.png"""
    stamp = time.strftime('%Y%m%d-%H%M%S', time.gmtime((ts_ms or 0) / 1000.0))
    h = hashlib.sha256(str(event_id).encode('utf-8')).hexdigest()[:8]
    return '%s-%s-%s' % (stamp, h, safe_filename(name, mime))


def link_unique(tmp_path, directory, name):
    """Give the finished temporary file a unique final name (atomic, never overwrites)."""
    stem, ext = os.path.splitext(name)
    for n in range(1, 1000):
        candidate = os.path.join(directory, name if n == 1 else '%s-%d%s' % (stem, n, ext))
        try:
            os.link(tmp_path, candidate)
        except FileExistsError:
            continue
        os.unlink(tmp_path)
        return candidate
    raise OSError('no free file name for %s' % name)


def msgtype_for(mime):
    major = (mime or '').split('/', 1)[0]
    return {'image': 'm.image', 'video': 'm.video', 'audio': 'm.audio'}.get(major, 'm.file')


def image_size(head):
    """(width, height) of a PNG, GIF or JPEG from its first bytes, else None."""
    try:
        if head[:8] == b'\x89PNG\r\n\x1a\n' and head[12:16] == b'IHDR':
            return struct.unpack('>II', head[16:24])
        if head[:6] in (b'GIF87a', b'GIF89a'):
            return struct.unpack('<HH', head[6:10])
        if head[:2] == b'\xff\xd8':
            i = 2
            while i + 9 < len(head):
                if head[i] != 0xFF:
                    i += 1
                    continue
                marker = head[i + 1]
                if marker == 0xFF:
                    i += 1
                    continue
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                seglen = struct.unpack('>H', head[i + 2:i + 4])[0]
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    h, w = struct.unpack('>HH', head[i + 5:i + 9])
                    return w, h
                i += 2 + seglen
    except struct.error:
        return None
    return None
