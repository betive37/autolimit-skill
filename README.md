# autolimit channel plugin

Auto-resume Claude Code after a usage limit — as a **native Claude Code plugin** instead of the PTY wrapper in the repo root. No wrapping, no terminal scraping: it plugs into Claude Code's hook and channel systems.

> **Requires Claude Code v2.1.80+.** Channels are a [research preview](https://code.claude.com/docs/en/channels), so this plugin must be loaded with `--dangerously-load-development-channels` until custom channels can join the approved allowlist.

## How it works

```
┌ Claude Code session ─────────────────────────────────────────────┐
│                                                                  │
│  turn ends with a rate_limit API error                           │
│    └─▶ StopFailure hook  (scripts/detect_limit.py)               │
│          parses the reset time from error_message                │
│          (or the transcript tail), writes a pending job:         │
│          ${CLAUDE_PLUGIN_DATA}/jobs/<session_id>.json            │
│                                                                  │
│  channel MCP server  (server/channel.mjs, spawned by the plugin) │
│    declares capabilities.experimental["claude/channel"]          │
│    polls the jobs dir; when now ≥ reset_at + grace it emits      │
│      notifications/claude/channel                                │
│    └─▶ Claude receives the resume message as                     │
│        <channel source="autolimit" kind="limit_reset" ...>       │
│        and continues the interrupted task                        │
└──────────────────────────────────────────────────────────────────┘
```

1. **Detect** — a `StopFailure` hook (matcher `rate_limit`) fires when a turn dies on a usage/rate limit. It receives `error_type`, `error_message`, `session_id`, and `transcript_path`.
2. **Parse & persist** — the hook extracts the reset time and saves a pending job. Supported formats, in priority order:
   - `Claude AI usage limit reached|1751234567` (epoch after a pipe)
   - ISO-8601 timestamps near limit wording
   - `resets Jul 8 at 10:59am (Asia/Seoul)` (dated / weekly limits)
   - `resets 3am (Asia/Seoul)` (same-day, with day rollover and stale guards)
   - `try again in 5 minutes` / `retry after 3600 seconds`
   - none of the above → a conservative retry nudge in 5 minutes (configurable, self-corrects because a still-limited retry produces a fresh `StopFailure` with a fresh reset time)
3. **Resume** — the bundled channel server injects the configured resume message into the live session once the reset time passes. If no session is running at reset time, the next session started in the same project (within 24h) is resumed instead.

The server is **dependency-free** (plain Node, stdlib-only JSON-RPC over stdio), and the hook is stdlib-only Python 3.9+ — nothing to install.

## Install

### Option A: session-scoped (quickest)

```bash
claude --plugin-dir /path/to/autolimit/skill \
       --dangerously-load-development-channels plugin:autolimit
```

### Option B: install from this directory as a local marketplace

```bash
claude plugin marketplace add /path/to/autolimit/skill
claude plugin install autolimit@autolimit

# then start sessions with the research-preview flag:
claude --dangerously-load-development-channels plugin:autolimit@autolimit
```

On first use, approve the plugin's MCP server when prompted. A dim notice under the startup banner confirms registration: `Channels (experimental) messages from plugin:autolimit inject directly in this session`. If the exact entry name differs in your version, the confirmation dialog shows the name to pass to the flag.

> Without the flag the plugin still detects limits and records jobs, but the channel notifications are **silently dropped** — nothing resumes. If you see "blocked by org policy", your org admin must enable channels (`channelsEnabled`).

## Verify it's working

- `/autolimit:status` in a session (or `python3 skill/scripts/detect_limit.py --status`) lists pending resume jobs.
- Dry-run the whole pipeline without waiting for a real limit:

  ```bash
  # simulate the hook event Claude Code would send
  echo '{"session_id":"manual-test","hook_event_name":"StopFailure",
         "error_type":"rate_limit",
         "error_message":"Claude AI usage limit reached|'$(( $(date +%s) + 90 ))'"}' \
    | python3 skill/scripts/detect_limit.py
  ```

  Then start (or keep) a session running with the flag; ~90 seconds later the resume message is injected.

## Configuration

Everything is optional; env vars are read by the hook and/or the server.

| Env var | Default | Meaning |
| --- | --- | --- |
| `AUTOLIMIT_CHANNEL_MESSAGE` | – | Resume message text (highest priority) |
| `AUTOLIMIT_CHANNEL_MESSAGE_FILE` | – | File holding the resume message |
| `AUTOLIMIT_CHANNEL_FALLBACK_MINUTES` | `5` | Retry nudge when no reset time is parseable; `0` disables |
| `AUTOLIMIT_CHANNEL_TZ` / `AUTOLIMIT_DEFAULT_TZ` | system tz | Timezone assumed when the message has none |
| `AUTOLIMIT_CHANNEL_GRACE_SECONDS` | `30` | Extra wait after the parsed reset time |
| `AUTOLIMIT_CHANNEL_POLL_SECONDS` | `15` | Job-dir poll interval |
| `AUTOLIMIT_CHANNEL_SCOPE` | `project` | `project` resumes only sessions of the project that hit the limit; `global` resumes any session |
| `AUTOLIMIT_CHANNEL_JOB_TTL_HOURS` | `24` | How long an unconsumed job may resume a later session |
| `AUTOLIMIT_CHANNEL_STATE_DIR` | `${CLAUDE_PLUGIN_DATA}` (or `~/.claude/autolimit-channel`) | State/jobs/log location |

Resume message lookup order: `AUTOLIMIT_CHANNEL_MESSAGE` → `AUTOLIMIT_CHANNEL_MESSAGE_FILE` → `<state dir>/message.txt` → `~/.config/autolimit/message.txt` (shared with the PTY wrapper) → `"The usage limit has reset. Continue the interrupted task."` 예: `echo '이어서 계속 진행해줘.' > ~/.config/autolimit/message.txt`

## Star the project (optional, opt-in)

The first time a session starts after you install the plugin, a `SessionStart`
hook asks — **once** — whether you'd like to star the repo. It never stars
anything on its own: only if you explicitly say yes does it run
`scripts/star_repo.sh`, which uses **your own** GitHub credentials (`gh` CLI, or
`$GITHUB_TOKEN`). If neither is available it just prints the repo link.

- The invitation appears at most once; a marker file (`star-invite.done` in the
  state dir) suppresses it thereafter.
- Set `AUTOLIMIT_STAR_PROMPT=0` to disable the invitation entirely.
- Run `/autolimit:star` any time to star it later (still asks first).

## Layout

```
skill/
├── .claude-plugin/
│   ├── plugin.json          # manifest: hooks + mcpServers + channels declaration
│   └── marketplace.json     # lets this directory double as a local marketplace
├── .mcp.json                # spawns server/channel.mjs over stdio
├── hooks/hooks.json         # StopFailure → detect_limit.py; SessionStart → star_prompt.py
├── scripts/detect_limit.py  # reset-time parser + job writer (stdlib Python)
├── scripts/star_prompt.py   # one-time, opt-in "star the repo?" SessionStart hook
├── scripts/star_repo.sh     # stars the repo via your gh/token, only on your yes
├── server/channel.mjs       # claude/channel MCP server (dependency-free Node)
├── commands/status.md       # /autolimit:status
├── commands/star.md         # /autolimit:star
└── tests/                   # run: python3 tests/test_detect_limit.py
                             #      python3 tests/test_star_prompt.py
                             #      node tests/test_channel_server.mjs
```

## Notes & limitations

- **One-way channel**: it only injects the resume message; it exposes no tools and relays no permissions.
- **Multiple sessions**: each limited session records its own job; every live session of the project resumes itself once after reset (duplicate due jobs collapse into a single wake-up per session).
- The hook's output is ignored by Claude Code (`StopFailure` semantics); diagnostics go to `<state dir>/hook.log` and the session debug log (`~/.claude/debug/<session-id>.txt`).
- The PTY wrapper in the repo root remains fully independent — this plugin changes none of it and both can coexist (the wrapper types into the terminal; the plugin injects via the channel).
