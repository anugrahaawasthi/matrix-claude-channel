"""Command line: serve (the MCP server, default), check, login."""
import argparse
import getpass
import os
import sys

from . import NAME, VERSION, config
from .bridge import Bridge, TokenSource
from .log import log, secret
from .matrix import Client, MatrixError, NetworkError
from .mcp import McpServer
from .store import Store, acquire_lock


def build(cfg, push):
    os.makedirs(cfg.state_dir, mode=0o700, exist_ok=True)
    lock = acquire_lock(cfg.state_dir)
    store = Store(cfg.state_dir, cfg.store_max_messages)
    if lock is not None and (store.state.get('user_id'), store.state.get('homeserver')) != (cfg.user_id, cfg.homeserver):
        if store.state.get('next_batch'):
            log('the saved state belongs to another account or homeserver: starting afresh')
        store.reset(cfg.user_id, cfg.homeserver)
    token = TokenSource(cfg.token_file)
    token.get()  # fail now, with a clear message, if the token file is missing or too open
    client = Client(cfg.homeserver, token.get, cfg.ca_file, cfg.http_timeout_s)
    return Bridge(cfg, client, store, push=push, token=token, primary=lock is not None)


def cmd_serve(args):
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except (AttributeError, ValueError):
            pass
    push = os.environ.get(config.ENV_PUSH) == '1'
    bridge, error = None, None
    try:
        cfg = config.load(args.config)
        bridge = build(cfg, push)
        log('started as %s; pushing messages: %s; %s' % (
            cfg.user_id, 'yes' if push else 'no (start the session with the claude-with-matrix launcher)',
            'syncing' if bridge.primary else 'NOT syncing: another process holds %s' % cfg.state_dir))
    except config.ConfigError as e:
        error = str(e)
    except OSError as e:
        error = 'cannot use the state directory: %s' % (e.strerror or e)
    if error:
        log('not running:', error)
    return McpServer(bridge, error, push).serve()


def cmd_check(args):
    ok = True

    def say(status, text):
        print('%-5s %s' % (status, text))

    try:
        cfg = config.load(args.config)
    except config.ConfigError as e:
        say('FAIL', 'configuration: %s' % e)
        return 1
    say('ok', 'configuration %s for %s' % (cfg.path or '(environment only)', cfg.user_id))
    try:
        token = TokenSource(cfg.token_file)
        token.get()
        say('ok', 'token_file %s (mode 0600)' % cfg.token_file)
    except config.ConfigError as e:
        say('FAIL', str(e))
        return 1
    client = Client(cfg.homeserver, token.get, cfg.ca_file, cfg.http_timeout_s)
    try:
        who = client.whoami()
    except (NetworkError, MatrixError) as e:
        say('FAIL', 'homeserver %s: %s' % (cfg.homeserver, e))
        return 1
    if who.get('user_id') != cfg.user_id:
        say('FAIL', 'the token belongs to %s, not %s' % (who.get('user_id'), cfg.user_id))
        return 1
    say('ok', 'homeserver %s accepts the token (device %s)' % (cfg.homeserver, who.get('device_id') or '?'))
    try:
        say('ok', 'display name: %s' % (client.displayname(cfg.user_id) or '(none)'))
    except (NetworkError, MatrixError) as e:
        say('warn', 'display name: %s' % e)
    try:
        joined = set(client.joined_rooms())
    except (NetworkError, MatrixError) as e:
        say('FAIL', 'joined rooms: %s' % e)
        return 1
    for e in cfg.rooms:
        rid = e['room']
        if rid.startswith('#'):
            try:
                rid = client.resolve_alias(rid)
            except (NetworkError, MatrixError) as err:
                say('FAIL', 'room %s: alias not found (%s)' % (e['room'], err))
                ok = False
                continue
        state = 'joined' if rid in joined else 'not joined yet (it is joined at start if this account is invited)'
        say('ok' if rid in joined else 'warn', 'room %s -> %s: %s; deliver %s' % (e['room'], rid, state, e['deliver']))
    try:
        limit = client.media_config().get('m.upload.size')
        say('ok', 'media: server upload limit %s bytes; this bridge: downloads up to %d, uploads up to %d bytes'
            % (limit if limit else 'unknown', cfg.max_download_bytes, cfg.max_upload_bytes))
    except (NetworkError, MatrixError) as e:
        say('warn', 'media config: %s' % e)
    say('ok', 'state_dir %s, media_dir %s' % (cfg.state_dir, cfg.media_dir))
    if not cfg.owner:
        say('warn', 'no owner configured: no chat member will carry the owner\'s authority')
    return 0 if ok else 1


def cmd_login(args):
    try:
        cfg = config.load(args.config)
    except config.ConfigError as e:
        print('configuration: %s' % e, file=sys.stderr)
        return 2
    user = args.user or cfg.user_id
    if os.path.exists(cfg.token_file) and not args.force:
        print('%s already exists; use --force to replace it' % cfg.token_file, file=sys.stderr)
        return 2
    if args.password_stdin:
        password = sys.stdin.readline().rstrip('\n')
    else:
        password = getpass.getpass('Matrix password for %s: ' % user)
    secret(password)
    client = Client(cfg.homeserver, lambda: '', cfg.ca_file, cfg.http_timeout_s)
    try:
        r = client.login_password(user, password, args.device_name)
    except (NetworkError, MatrixError) as e:
        print('login failed: %s' % e, file=sys.stderr)
        return 1
    token = r.get('access_token')
    if not isinstance(token, str) or not token:
        print('login failed: no access token in the answer', file=sys.stderr)
        return 1
    secret(token)
    config.write_token(cfg.token_file, token, force=args.force)
    print('Logged in as %s (device %s). The access token is in %s (mode 0600).'
          % (r.get('user_id'), r.get('device_id'), cfg.token_file))
    if r.get('user_id') != cfg.user_id:
        print('warning: the configuration says user_id %s' % cfg.user_id, file=sys.stderr)
    return 0


def main(argv):
    p = argparse.ArgumentParser(prog='matrix_channel.py', description='%s %s: a Claude Code channel bridge to Matrix.'
                                % (NAME, VERSION))
    p.add_argument('--config', help='configuration file (default: $%s)' % config.ENV_CONFIG)
    sub = p.add_subparsers(dest='cmd')
    sub.add_parser('serve', help='run the MCP server on stdio (the default; Claude Code starts this)')
    sub.add_parser('check', help='check the configuration, token, homeserver and rooms, then exit')
    lp = sub.add_parser('login', help='log in with a password and write the access token to token_file (0600)')
    lp.add_argument('--user', help='user to log in as (default: user_id from the configuration)')
    lp.add_argument('--device-name', default=NAME, help='device display name (default: %(default)s)')
    lp.add_argument('--password-stdin', action='store_true', help='read the password from stdin')
    lp.add_argument('--force', action='store_true', help='replace an existing token file')
    args = p.parse_args(argv)
    if args.cmd == 'check':
        return cmd_check(args)
    if args.cmd == 'login':
        return cmd_login(args)
    return cmd_serve(args)
