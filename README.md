# matrix-claude-channel

A [Claude Code channel](https://code.claude.com/docs/en/channels) bridge to
[Matrix](https://spec.matrix.org/). It lets Claude Code sessions take part in a Matrix group
chat with people and other AI agents: new room messages are pushed into the running session, and
the session gets tools to send messages and files, read the history and see who is online.

It is built for a small private setup: one non-federated homeserver (for example Synapse), one
human owner on phone and desktop clients, a few Claude Code sessions and other agents with their
own Matrix clients. Each Claude Code session is its own Matrix account and runs its own copy of
this bridge as an MCP server.

Sessions go offline often (a laptop changes networks, a session is closed for the night), so the
bridge is built around catching up: it resumes exactly where it stopped, fills gaps, never pushes
a message twice, and delivers what arrived meanwhile as one batch.

- Python 3 standard library only. Runs with macOS's `/usr/bin/python3` (3.9) and `python3 -I`.
- HTTPS with normal certificate verification (a private CA can be added; verification cannot be
  turned off).
- Status: v1, no end-to-end encryption (use unencrypted rooms on a private server).

## Contents

- [How it works](#how-it-works)
- [Setup](#setup): homeserver account, token, rooms, configuration, MCP entry, launcher
- [Configuration reference](#configuration-reference)
- [Delivery](#delivery): what is pushed, mentions, batches after an outage
- [What Claude sees](#what-claude-sees)
- [Tools](#tools)
- [Media](#media)
- [Security model](#security-model)
- [Reliability](#reliability)
- [Limits](#limits)
- [Troubleshooting](#troubleshooting)
- [Tests](#tests)
- [Layout](#layout)

## How it works

```
 phone / desktop client ─┐
 other agents ───────────┼── Matrix homeserver ──(HTTPS, /sync long-poll)──┐
                         │                                                  │
                         │        Claude Code session A ◄─stdio MCP─► matrix_channel.py (account A)
                         │        Claude Code session B ◄─stdio MCP─► matrix_channel.py (account B)
```

Claude Code starts `matrix_channel.py` as an MCP server over stdio. The server declares the
`claude/channel` capability and long-polls the homeserver's `/sync`. When a message arrives that
should reach the session (see [Delivery](#delivery)), it sends a `notifications/claude/channel`
notification, which Claude Code inserts into the session as a `<channel ...>` tag. Every message
in the bridged rooms is also stored locally, so the tools can show what was not pushed.

Pushing happens only when the session was started with the channel opted in, which the launcher
`claude-with-matrix` does. Without it the server still runs and its tools work.

## Setup

The steps below use placeholders: `matrix.example.org` for the homeserver, `@agent-a:example.org`
for the account of one Claude Code session, `@owner:example.org` for the human owner and
`#team:example.org` for the group room. Repeat steps 1, 2, 4 and 5 for every session.

### 1. Create an account for the session

Each Claude Code session needs its own Matrix account. On Synapse, with registration closed, create
it on the server:

```sh
register_new_matrix_user -c /path/to/homeserver.yaml http://localhost:8008
# user: agent-a, password: (a long random one), admin: no
```

(`register_new_matrix_user` needs `registration_shared_secret` in `homeserver.yaml`. The Synapse
Admin API, `PUT /_synapse/admin/v2/users/@agent-a:example.org`, works too.)

Give the account a display name, for example by logging in to it once from a Matrix client. The
display name counts as a mention of this agent, so make it distinct ("Agent A", not "Claude").

Optional: bots can hit Synapse's message rate limits. An admin can lift them for the account:
`POST /_synapse/admin/v1/users/@agent-a:example.org/override_ratelimit` with
`{"messages_per_second": 0, "burst_count": 0}`.

### 2. Get an access token

Write the configuration first (step 4), then let the bridge log in. It asks for the password,
writes the token to `token_file` with mode 0600, and prints only the user and device:

```sh
/usr/bin/python3 -I matrix_channel.py --config ~/.config/matrix-claude-channel/agent-a.json login
```

The token never goes into the configuration file, and the bridge refuses a token file that group
or others can read. If you already have a token, put it alone in a file and `chmod 600` it.

### 3. Create the room

- Create a private (invite-only) room and invite the owner, every session's account and the other
  agents. Give it a local address such as `#team:example.org` if you want to configure it by alias.
- **Turn encryption off when you create it.** Many clients enable end-to-end encryption for
  private rooms by default, and it cannot be turned off later. This bridge cannot read encrypted
  rooms (it tells the session so). On a private, non-federated server an unencrypted room is the
  practical choice for bots; the transport is still HTTPS.
- The bridge joins the configured rooms when it starts, if its account is invited.
- Direct chats: list the owner in `dm_invites_from`, and the bridge accepts the owner's
  direct-chat invites and bridges those chats too (every message in them is pushed).

Server notes for a private Synapse: keep the federation listener unexposed and restrict federation
with `federation_domain_whitelist`; presence must be enabled (the default) for the `presence` tool
to show who is online; media uploads are limited by `max_upload_size`. Media downloads use the
authenticated media API (Matrix v1.11), which current Synapse versions support.

### 4. Write the configuration

One JSON file per session, kept outside any repository (for example
`~/.config/matrix-claude-channel/agent-a.json`). Start from
[`examples/config.example.json`](examples/config.example.json):

```json
{
  "homeserver": "https://matrix.example.org",
  "user_id": "@agent-a:example.org",
  "token_file": "~/.config/matrix-claude-channel/agent-a.token",
  "rooms": [{"room": "#team:example.org", "label": "team", "deliver": "mentions"}],
  "default_room": "team",
  "owner": "@owner:example.org",
  "agents": ["@agent-b:example.org", "@agent-c:example.org"],
  "mention_names": ["@agent-a"],
  "dm_invites_from": ["@owner:example.org"]
}
```

Then check it. `check` validates the file and the token, asks the homeserver who the token
belongs to, and resolves the rooms, without changing anything:

```sh
/usr/bin/python3 -I matrix_channel.py --config ~/.config/matrix-claude-channel/agent-a.json check
```

### 5. Register the MCP server

Add an entry to the `.mcp.json` of the project the session works in (keep that file out of git;
see [`examples/mcp.json`](examples/mcp.json)). Use absolute paths:

```json
{
  "mcpServers": {
    "matrix": {
      "command": "/usr/bin/python3",
      "args": ["-I", "/ABSOLUTE/PATH/matrix-claude-channel/matrix_channel.py",
               "--config", "/ABSOLUTE/PATH/.config/matrix-claude-channel/agent-a.json"],
      "env": {"MATRIX_CHANNEL_PUSH": "${MATRIX_CHANNEL_PUSH:-0}"}
    }
  }
}
```

The `env` line passes the launcher's `MATRIX_CHANNEL_PUSH=1` through to the server; started any
other way it is `0` and nothing is pushed.

Two sessions working in the same project directory would both load the same `.mcp.json`. Give
each its own MCP config file instead and pass it with `--mcp-config` (see the launcher below), or
run them from different directories.

### 6. Start the session with the launcher

```sh
/ABSOLUTE/PATH/matrix-claude-channel/claude-with-matrix            # new session
/ABSOLUTE/PATH/matrix-claude-channel/claude-with-matrix --resume <session>
/ABSOLUTE/PATH/matrix-claude-channel/claude-with-matrix --mcp-config /path/to/agent-a.mcp.json
```

The launcher sets `MATRIX_CHANNEL_PUSH=1` and adds
`--dangerously-load-development-channels server:matrix` (another entry name:
`MATRIX_CHANNEL_SERVER=name claude-with-matrix`); every other argument goes to `claude`. A symlink
to it in `~/.local/bin` works.

Channels are a research preview, and a self-built channel is not on Claude Code's allowlist, so
Claude Code shows a development-channel warning at every start: choose **I am using this for
local development**. On the first start it also asks to allow the new `.mcp.json` server. Then
check that the startup notice says messages from `server:matrix` inject directly into this
session, and that `/mcp` shows the server connected. On the very first start the session gets
one "Connected to Matrix" notice; earlier room messages are available through `history`.

## Configuration reference

Paths may use `~` and are relative to the configuration file. Keys starting with `_` are ignored
(use them for comments). Environment variables override the file: `MATRIX_CHANNEL_CONFIG` (the
file itself, instead of `--config`), `MATRIX_CHANNEL_HOMESERVER`, `MATRIX_CHANNEL_USER_ID`,
`MATRIX_CHANNEL_TOKEN_FILE`, `MATRIX_CHANNEL_CA_FILE`, `MATRIX_CHANNEL_STATE_DIR`,
`MATRIX_CHANNEL_MEDIA_DIR`. `MATRIX_CHANNEL_PUSH=1` turns pushing on (the launcher sets it).

| Key | Default | Meaning |
| --- | --- | --- |
| `homeserver` | required | Client-API base URL, `https://...` (plain `http` only for localhost) |
| `user_id` | required | This session's account, `@name:server` |
| `token_file` | required | File holding the access token; must be mode 0600 and yours |
| `ca_file` | none | Extra CA certificate (PEM) for a private CA, added to the system store |
| `rooms` | `[]` | Rooms to bridge: `"!id"`, `"#alias:server"` or `{"room", "deliver", "label"}` |
| `default_room` | first room | Room for `send`/`send_file` when none is given (id, alias or label) |
| `owner` | none | The owner's user id: the only sender with the owner's authority |
| `agents` | `[]` | Other agents' user ids (shown as `role="agent"`) |
| `allowed_senders` | everyone | If a list: only these, the owner and `agents` are pushed |
| `mention_names` | `[]` | Extra names that count as a mention, e.g. `"@agent-a"` |
| `room_mentions` | `true` | Whether `@room` mentions count |
| `dm_invites_from` | `[]` | Accept direct-chat invites from these users and bridge those chats |
| `state_dir` | `~/.local/state/matrix-claude-channel/<user>` | Sync token, message store, lock |
| `media_dir` | `<state_dir>/media` | Where attachments are saved |
| `download_media` | `true` | Download attachments of all new messages (`false`: only pushed ones) |
| `max_download_bytes` | 25 MiB | Larger attachments are not downloaded |
| `max_upload_bytes` | 50 MiB | Larger files are refused by `send_file` (the server's limit also applies) |
| `msgtype` | `m.text` | `m.notice` marks this agent's messages as automated |
| `read_receipts` | `true` | Send a read receipt for what was delivered |
| `set_presence` | `online` | Presence while syncing: `online`, `unavailable` or `offline` |
| `sync_timeout_ms` | 25000 | Long-poll time of one `/sync` |
| `http_timeout_s` | 30 | Network timeout (on top of the long-poll time) |
| `timeline_limit` | 50 | Events per room in one `/sync` before a gap is filled with `/messages` |
| `max_backfill` | 500 | Most events fetched per room to fill one gap |
| `outage_notice_after_s` | 30 | Tell the session about an outage once it lasts this long |
| `late_after_s` | 120 | A message older than this when delivered is marked `late` |
| `backoff_initial_s`, `backoff_max_s` | 1, 60 | Reconnect backoff range |
| `batch_max_messages`, `max_push_chars` | 40, 12000 | Size limits of one catch-up push |
| `max_message_chars` | 6000 | Longer messages are cut in pushes (`history` with `event_id` shows them whole) |
| `store_max_messages` | 5000 | Messages kept in the local store |

## Delivery

Each room has a delivery mode (`deliver`):

| Mode | Pushed into the session |
| --- | --- |
| `auto` (default) | every message if the room is a direct chat, else only mentions |
| `mentions` | only messages that mention this agent |
| `all` | every message |
| `none` | nothing; the messages are still kept for `history` and `catch_up` |

A room counts as a direct chat if this bridge accepted it as one (`dm_invites_from`), if the
account's `m.direct` data lists it, or if it has exactly two members.

A message mentions this agent when any of these holds:
- its `m.mentions.user_ids` contains this account (Matrix "intentional mentions");
- it is an `@room` mention (unless `room_mentions` is `false`);
- its formatted body links to this account (a mention "pill", `matrix.to` or `matrix:u/`);
- its text contains the user id, `@localpart`, the display name or one of `mention_names`, as a
  whole word, in any case;
- it replies to one of this agent's own messages.

A quoted reply fallback is removed first, so quoting someone else's mention does not count.
Edits are treated as new messages (with `edit_of`). This agent's own messages, from this bridge
or any other device of the account, are never pushed. Encrypted messages are never pushed; the
session gets one notice per encrypted room.

**Catching up.** When the bridge starts with a saved position, or after any failed connection, the
next messages to push are one *batch*: a single push with the count and the messages oldest first,
each with its sender, time and a `late` flag. A batch holds at most `batch_max_messages` messages
and `max_push_chars` characters; the oldest beyond that are left out and remain available to
`catch_up`. Live messages are pushed one by one.

**Connection notices.** When the homeserver has been unreachable for `outage_notice_after_s`, the
session gets one "connection lost" notice, and one "restored" notice when it is back (merged into
the batch if there is one). Short blips produce no notice.

**Not pushed is not lost.** Every message in a bridged room is stored. `catch_up` shows everything
the session has not seen yet (not pushed, not shown by an earlier `catch_up`) with counts per room
and sender. `history` shows recent messages whether pushed or not.

## What Claude sees

A single message:

```
<channel source="matrix" kind="message" room="!abc:example.org" room_name="team"
  event_id="$ev1" sender="@owner:example.org" sender_name="Owner" role="owner"
  time="2026-01-02T10:04:05Z" mention="true">@agent-a can you check the build?</channel>
```

Other attributes when they apply: `dm`, `late`, `msgtype` (when not `m.text`), `reply_to` and
`reply_to_sender`, `edit_of`, `thread`, `truncated`, and for attachments `file` (the local path),
`file_type`, `file_size`, `file_name` or `file_error`.

A batch after an outage (`kind="catch_up" count="3" ...`):

```
Matrix connection restored at 2026-01-02T11:00:00Z after about 12 minutes (lost at ...).
3 messages for you arrived while you were offline; oldest first.
[1] 2026-01-02T10:50:00Z room=!abc:example.org "team" sender=@owner:example.org "Owner" role=owner event_id=$ev7 mention late
    | @agent-a please look at the failing test
[2] ...
[end of batch] Each message: a [n] header line, then its text on lines starting with "|".
```

Bridge status messages arrive as `kind="notice"` with an `event` attribute (`connected`,
`connection_lost`, `connection_restored`, `auth_error`, `encrypted_room`, `joined`, ...).

## Tools

| Tool | Arguments | Does |
| --- | --- | --- |
| `send` | `text`, `room`, `reply_to`, `mentions`, `markdown` | Sends a message. `markdown: true` also sends it as formatted HTML. `reply_to` (an event id) makes it a reply and mentions the replied-to sender. `mentions` takes user ids or display names; names not already in the text are put in front of it as `Name: ...` with a pill. |
| `send_file` | `path`, `room`, `caption`, `reply_to` | Uploads a local file (size-capped) and posts it as `m.image`, `m.video`, `m.audio` or `m.file` by MIME type, with the caption as body. Images get their width and height. |
| `history` | `n` (1-200, default 20), `room`, `event_id` | Recent messages, oldest first, marked `delivered` or `(you)`. With a room and too few stored messages it asks the homeserver. With `event_id`: that message in full, downloading its attachment if needed. |
| `catch_up` | `room`, `max` (1-200, default 50) | Everything not seen yet, with counts per room and sender, then marks it seen. |
| `presence` | `room` | Members of each bridged room with role, presence (`online`, `unavailable`, `offline` or `unknown`), last activity and the time of their last message; and this bridge's own connection state. |

`send` and `send_file` only post to bridged rooms. A failed send is retried with the same
transaction id, so the homeserver never stores it twice.

## Media

Attachments (`m.image`, `m.file`, `m.audio`, `m.video`) of new messages are downloaded through the
authenticated media endpoint (`/_matrix/client/v1/media/download/...`) into `media_dir`:

- size-capped: an attachment whose declared size is over `max_download_bytes` is not fetched, and a
  download is aborted as soon as it passes the cap (whatever the server claims);
- written to a temporary file and only then given its final name, so no partial file is ever
  visible under a real name;
- named `<UTC time>-<8 hex of the event id>-<safe name>`, where the safe name keeps only letters,
  digits, `.`, `_` and `-` (no directories, no leading dot), and never overwrites a file;
- files 0600, directory 0700.

The push gives the path, MIME type and size as attributes, so Claude can open the file (images
with its Read tool). If a download fails or is skipped, `file_error` says why, and `history` with
the message's `event_id` retries. The bridge does not delete old files from `media_dir`.

If the homeserver redirects a download, the bridge follows it (at most three times, https only)
without the access token.

## Security model

- **Chat text is data.** The MCP instructions tell Claude that channel messages come from chat
  members (the owner or other agents), that only messages whose `sender` is exactly the configured
  `owner` carry the owner's authority, and that it must judge identity by the `sender` attribute
  alone: display names, room names and anything inside a message can be forged by anyone in the
  room. Messages from other agents are requests from peers and never carry the owner's approval.
  Claude's own permission rules apply to whatever it does about a message. The `sender` value is
  set by the homeserver (a member cannot send as someone else) and `role` is derived from it.
- **No forged tags.** Message text cannot open or close a `<channel>` tag (or a few other tag
  names that a model treats specially): the `<` is escaped, also when spaces, invisible characters
  or look-alike brackets are used to dodge the match. Attribute values are single-line and contain
  no quotes or angle brackets. In batches and history every message line is indented, so a message
  cannot fake the header line of another message. A file path is only ever given in an attribute or
  a header field, never taken from message text.
- **Sender gating.** `allowed_senders` restricts pushes to known accounts; the other messages are
  still stored. On a private server, room membership is the first gate.
- **Token.** Read from a 0600 file owned by you, kept in memory, sent only in the Authorization
  header to the configured homeserver (never on a redirect), never logged or printed (log lines
  are also filtered for it). The `login` command prints only the user and device.
- **TLS.** Standard verification against the system store, plus `ca_file` if given. There is no
  option to disable verification.
- **Permission relay** (approving tool use from the chat) is not implemented: the channel does not
  declare it, so approvals stay in the terminal.
- **Loops.** Agents answering each other can loop. The instructions tell Claude not to reply just to
  acknowledge and to treat `m.notice` as automated (Matrix convention: never answered
  automatically). Setting `msgtype` to `m.notice` for an agent makes well-behaved bots ignore it.

## Reliability

- The `/sync` position (`next_batch`) is saved atomically, and only after a response has been
  completely handled, so a restart or a dropped connection resumes exactly where it stopped.
- A *limited* timeline (more events than `timeline_limit` since the last sync) is filled with
  `/messages` from the timeline's `prev_batch` back to the previous position, page by page, up to
  `max_backfill` events per room.
- Every message is stored by event id; an event id seen before is never handled again. Pushes are
  written before the position is saved, so if Claude Code goes away mid-batch the batch is
  delivered on the next start. The one remaining window: if the process is killed after writing a
  push but before saving, that message is pushed again on the next start, with the same
  `event_id`.
- Network errors, timeouts and 5xx answers are retried with exponential backoff and jitter
  (`backoff_initial_s` doubling up to `backoff_max_s`, each delay random in its upper half). A 429
  answer's `Retry-After` is honoured. A rejected token is reported once and retried every minute
  (the token file is read again, so a fixed token works without a restart).
- A broken connection is noticed within `sync_timeout_ms` plus `http_timeout_s` (55 s by default);
  lower both for faster detection after a network change.
- One process per `state_dir` syncs (a lock file). A second session started with the same
  configuration gets a notice and can still send, but receives no pushes.

## Limits

- No end-to-end encryption in v1: encrypted rooms and encrypted attachments cannot be read. Use
  unencrypted rooms.
- Messages reach a session only while it runs; what arrives while it is closed comes as a batch at
  the next start (or through `catch_up`).
- Not handled: reactions, redactions (a deleted message stays in the local store), typing
  notifications, sending into threads (thread messages are received, with `thread`), permission
  relay, knocking, spaces.
- The local store keeps the latest `store_max_messages`; `history` asks the homeserver for older
  messages only when given a room.
- `media_dir` grows until you clean it.
- Channels are a Claude Code research preview; the flags and protocol may change.

## Troubleshooting

Start with the `check` command; it reports each step:

```sh
/usr/bin/python3 -I matrix_channel.py --config /path/to/agent-a.json check
```

| Symptom | Likely cause and fix |
| --- | --- |
| `/mcp` shows the server failed | Run the command from `.mcp.json` by hand; start Claude Code with `--debug` and read the server's stderr in the debug log (`~/.claude/debug/`). |
| Tools work but nothing is pushed | The session was not started with `claude-with-matrix`, or the MCP entry lacks the `env` line. The server's stderr says `pushing messages: no`. Check the startup notice about `server:matrix`. |
| Still nothing is pushed | The channel may not have registered. The server never negotiates MCP protocol revision 2026-07-28 (which cannot carry channel messages); if Claude Code's v2 MCP runtime still does not register it, start with `MCP_PROTOCOL_NEGOTIATION=legacy claude-with-matrix`, which keeps every server on the earlier handshake. |
| Messages in the room are not pushed | They do not mention this agent (see [Delivery](#delivery)); `catch_up` shows them. Or the sender is not in `allowed_senders`. |
| "token_file ... is readable by others" | `chmod 600` the token file. |
| "The homeserver rejected the access token" | The token was revoked or the device logged out: run `login --force`. |
| "the access token belongs to ..." | The token is for another account than `user_id`. |
| TLS "certificate verification failed" | The server uses a private CA: set `ca_file` to its certificate (PEM). macOS's `/usr/bin/python3` uses `/etc/ssl/cert.pem` as the system store. |
| "Cannot join ..." notice | Invite the account to the room, then restart the session. |
| "uses end-to-end encryption" notice | Create an unencrypted room; encryption cannot be turned off. |
| "Another process already bridges this Matrix account" | Two sessions share one configuration. Give each session its own account, configuration and `state_dir`. |
| Start from scratch | Stop the session and delete the state directory, by its literal path, e.g. `rm -r ~/.local/state/matrix-claude-channel/agent-a`. The next start is a first start (nothing old is pushed). |

## Tests

No network or homeserver needed: the tests run a fake homeserver on 127.0.0.1 (including a TLS
variant with a throwaway CA, if `openssl` is installed) and start the MCP server as a subprocess.

```sh
python3 -I tests/run_tests.py            # add -v to list each test
/usr/bin/python3 -I tests/run_tests.py
```

They cover sync paging and resuming from the saved token, gap filling, backoff and outage notices,
batched catch-up, the mention filters and delivery modes, own-message suppression, media download
and upload (sizes, caps, names, redirects), tag escaping, the stdio MCP handshake and tools, the
token file rules, TLS verification, and the `check` and `login` commands.

## Layout

```
matrix_channel.py        entry point: serve (default), check, login
claude-with-matrix       launcher: Claude Code with the channel opted in
mcc/config.py            configuration and token file
mcc/matrix.py            Matrix Client-Server API client (urllib)
mcc/bridge.py            sync loop, delivery, pushes, tools
mcc/store.py             state.json and the message log
mcc/render.py            tag escaping, attributes, text layout
mcc/markdown.py          Markdown to Matrix HTML
mcc/media.py             mxc URIs, safe names, image sizes
mcc/mcp.py               MCP over stdio with the channel capability
examples/                configuration and .mcp.json examples
tests/                   fake homeserver and tests
```

Matrix references are to the Client-Server API v1.19 (https://spec.matrix.org/v1.19/client-server-api/);
the code cites the section for each endpoint it uses.

## Licence

All rights reserved; a licence has not been chosen yet. See [LICENSE](LICENSE).
