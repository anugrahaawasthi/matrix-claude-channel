"""A small, safe Markdown to HTML converter for Matrix `formatted_body`.

Matrix rich text uses format "org.matrix.custom.html" with a recommended tag subset
(https://spec.matrix.org/v1.19/client-server-api/#mroommessage-msgtypes, m.text). This converter
emits only tags from that subset: p, br, strong, em, del, code, pre, a, h1-h6, blockquote, ul, ol,
li, hr. Every piece of the input is HTML-escaped first, so raw HTML in the input is shown as text,
and links are only made for http, https, mailto and matrix: URIs.

Supported: paragraphs (single line breaks kept), # headings, fenced code blocks, > quotes,
- / * / + lists, 1. lists, --- rules, `code`, **bold**, __bold__, *italic*, _italic_,
~~strike~~, [text](url).
"""
import html
import re

SAFE_SCHEMES = ('http://', 'https://', 'mailto:', 'matrix:')

_FENCE = re.compile(r'^\s{0,3}(`{3,}|~{3,})\s*([A-Za-z0-9_+.#-]*)\s*$')
_HEADING = re.compile(r'^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$')
_RULE = re.compile(r'^\s{0,3}([-*_])(?:\s*\1){2,}\s*$')
_UL = re.compile(r'^\s{0,3}[-*+]\s+(.*)$')
_OL = re.compile(r'^\s{0,3}(\d{1,9})[.)]\s+(.*)$')
_QUOTE = re.compile(r'^\s{0,3}>\s?(.*)$')


def _emphasis(s):
    s = re.sub(r'\*\*(?=\S)(.+?)(?<=\S)\*\*', r'<strong>\1</strong>', s)
    s = re.sub(r'(?<![A-Za-z0-9_])__(?=\S)(.+?)(?<=\S)__(?![A-Za-z0-9_])', r'<strong>\1</strong>', s)
    s = re.sub(r'(?<![*\w])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![*\w])', r'<em>\1</em>', s)
    s = re.sub(r'(?<![A-Za-z0-9_])_(?=[^\s_])(.+?)(?<=[^\s_])_(?![A-Za-z0-9_])', r'<em>\1</em>', s)
    s = re.sub(r'~~(?=\S)(.+?)(?<=\S)~~', r'<del>\1</del>', s)
    return s


def inline(text):
    text = text.replace('\x00', '').replace('\x01', '')
    held = []

    def hold(fragment):
        held.append(fragment)
        return '\x00%d\x01' % (len(held) - 1)

    text = re.sub(r'(`+)(.+?)\1', lambda m: hold('<code>%s</code>' % html.escape(m.group(2).strip(' '))), text)

    def link(m):
        label, url = m.group(1), m.group(2).strip()
        if not url.lower().startswith(SAFE_SCHEMES):
            return m.group(0)
        return hold('<a href="%s">%s</a>' % (html.escape(url, quote=True), _emphasis(html.escape(label, quote=False))))

    text = re.sub(r'\[([^\]\n]+)\]\(([^()\s]+)\)', link, text)
    text = _emphasis(html.escape(text, quote=False))
    for _ in range(3):  # placeholders may sit inside held fragments only one level deep
        text = re.sub(r'\x00(\d+)\x01', lambda m: held[int(m.group(1))], text)
    return text


def to_html(text):
    lines = str(text).replace('\r\n', '\n').replace('\r', '\n').split('\n')
    out = []
    para = []

    def flush():
        if para:
            out.append('<p>%s</p>' % '<br>'.join(inline(p) for p in para))
            del para[:]

    i = 0
    while i < len(lines):
        line = lines[i]
        m = _FENCE.match(line)
        if m:
            flush()
            fence, lang = m.group(1), m.group(2)
            code = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith(fence[0] * len(fence)):
                code.append(lines[i])
                i += 1
            i += 1  # the closing fence (or the end)
            cls = ' class="language-%s"' % html.escape(lang, quote=True) if lang else ''
            out.append('<pre><code%s>%s</code></pre>' % (cls, html.escape('\n'.join(code) + '\n', quote=False)))
            continue
        if not line.strip():
            flush()
            i += 1
            continue
        m = _HEADING.match(line)
        if m:
            flush()
            n = len(m.group(1))
            out.append('<h%d>%s</h%d>' % (n, inline(m.group(2)), n))
            i += 1
            continue
        if _RULE.match(line):
            flush()
            out.append('<hr>')
            i += 1
            continue
        if _QUOTE.match(line):
            flush()
            inner = []
            while i < len(lines) and _QUOTE.match(lines[i]):
                inner.append(_QUOTE.match(lines[i]).group(1))
                i += 1
            out.append('<blockquote>%s</blockquote>' % to_html('\n'.join(inner)))
            continue
        for rx, tag in ((_UL, 'ul'), (_OL, 'ol')):
            m = rx.match(line)
            if m:
                flush()
                items, start = [], m.group(1) if tag == 'ol' else None
                while i < len(lines) and rx.match(lines[i]):
                    items.append(rx.match(lines[i]).groups()[-1])
                    i += 1
                attr = ' start="%d"' % int(start) if start and int(start) != 1 else ''
                out.append('<%s%s>%s</%s>' % (tag, attr, ''.join('<li>%s</li>' % inline(t) for t in items), tag))
                break
        else:
            para.append(line)
            i += 1
    flush()
    return ''.join(out)


def plain_to_html(text):
    """Plain text as HTML (escaped, line breaks kept) for a formatted body that needs pills."""
    return '<br>'.join(html.escape(line, quote=False) for line in str(text).replace('\r\n', '\n').split('\n'))
