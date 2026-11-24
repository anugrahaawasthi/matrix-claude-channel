"""Logging to stderr (Claude Code keeps an MCP server's stderr in its debug log).

Secrets registered with `secret()` are replaced by "[redacted]" in every line, as a second line
of defence: no code path is meant to log a token in the first place.
"""
import sys
import threading

_secrets = set()
_lock = threading.Lock()
PREFIX = 'matrix-channel:'


def secret(value):
    if value and len(value) >= 6:
        with _lock:
            _secrets.add(value)


def redact(text):
    text = str(text)
    with _lock:
        for s in _secrets:
            if s in text:
                text = text.replace(s, '[redacted]')
    return text


def log(*parts):
    line = redact(' '.join(str(p) for p in parts))
    try:
        print(PREFIX, line, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass  # stderr gone: nothing useful to do
