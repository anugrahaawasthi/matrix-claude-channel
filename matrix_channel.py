#!/usr/bin/env python3
"""matrix-claude-channel: a Claude Code channel bridge to Matrix (an MCP server on stdio).

  python3 -I matrix_channel.py --config agent.json          the MCP server (Claude Code starts it)
  python3 -I matrix_channel.py --config agent.json check    check configuration, token and rooms
  python3 -I matrix_channel.py --config agent.json login    get an access token with a password

New room messages are pushed into the session only when MATRIX_CHANNEL_PUSH=1, which the
launcher claude-with-matrix sets. Standard library only; Python 3.9 or later.
"""
import os
import sys

# `python3 -I` leaves the script's directory off sys.path: add it (resolving symlinks).
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from mcc.cli import main  # noqa: E402

if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
