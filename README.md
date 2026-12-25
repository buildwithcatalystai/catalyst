# Catalyst — the trusted Company Brain, inside Claude Code

[Catalyst](https://buildwithcatalyst.ai) is your company's hive mind —
where your company's know-how compounds instead of evaporating.

Today every solved problem ends up in someone's head or a dead chat log,
and the next team starts from zero. Catalyst turns each one into proven,
trust-scored intelligence the whole company can draw on. The compounding
is the point: the organisation gets permanently smarter, Catalyst takes
on more of the work it has already learned, and your people stay on the
frontier instead of re-solving what's known.

This plugin wires Claude Code into Catalyst: it ships the skill, the
MCP-server pointer, and the tool-isolation hook. The **catalyst backend
+ MCP server itself you self-host** on your own machine; this plugin is
the lightweight install that connects Claude Code to them.

## Install

```sh
/plugin marketplace add buildwithcatalystai/catalyst
/plugin install catalyst@catalyst-aibuilder
```

Then, in the directory where you'll use Catalyst (or your home),
copy `.env.example` to `.env` and edit it:

```sh
cp .env.example .env
# edit .env to point at your self-hosted catalyst-mcp + catalyst-builder
```

### In Codex

```sh
codex plugin marketplace add buildwithcatalystai/catalyst
codex plugin add catalyst@catalyst-aibuilder
codex mcp login catalyst-mcp
```

Codex runs a plugin's hooks only after you approve them: open `/hooks` in the CLI, or **Settings > Hooks** in
the desktop app, and trust Catalyst's. Until then Catalyst's tools work but the conversation does not sync.
Codex asks again after each plugin update. (The status line is Claude Code only.)

## What syncs

Once a session is in a Mindspace, its messages, replies and tool calls go to that Mindspace's conversation.
Each one carries the session's id and name and the email and account id you are signed in to Claude Code or
Codex with. Sign-in tokens never leave your machine.

A session with **no Mindspace** sends less, and only when your company has turned this on and your memory is on:
what you typed and the assistant's closing reply to it, once per finished turn, with the session's name and the
name of the folder it ran in. No thinking, no tool calls, no tool output and no file contents leave your machine
on this path. Catalyst reads it into your own memory as a private conversation; only engineering work goes on to
update an expertise. Switch it off under Wingman Preferences, or keep one folder out from the session's page in Memory.
A session a script started is never sent.

**Syncing a tab's past.** Nothing older is sent by itself. `/catalyst:sync` lists your Claude Code and Codex tabs of
the last 7 days that had no Mindspace — name, folder, when you last worked in it, how many turns, and whether
Catalyst already has them — and you say which ones to sync: one tab, a few, this tab, or all. For a chosen tab it
reads the session's own file on your machine, asks Catalyst which turns it already holds, and sends only the
missing ones, in the background. Syncing a tab again sends nothing twice. Sending takes seconds; memory then
reads the tab a day at a time, starting within a minute, and the command tells you how many days are read and
about how long is left. A turn that ended with Catalyst open in
the tab is left out (it already went to its Mindspace), and so is a turn still running.

## Configure

`.env` exposes two URLs:

| Variable | Default | What it is |
|---|---|---|
| `CATALYST_MCP_URL` | `http://localhost:9000/mcp` | Where catalyst-mcp listens |

Point this at wherever you ran `start.sh`. The MCP server handles the backend connection internally — no other URLs needed.

## Self-hosting the backend

The plugin assumes you already have catalyst-builder + catalyst-mcp
running. To set those up, see the catalyst-builder repo. The
short version:

```sh
git clone https://github.com/buildwithcatalystai/catalyst-builder.git
cd catalyst-builder && ./start.sh
```

## Use

```
/catalyst
/catalyst build *
```

On first call, Claude Code will trigger an OAuth flow against your
backend. A browser opens to your `CATALYST_BACKEND_URL`, you log in
(or sign up if it's the first run), Claude Code stores the JWT, and
the build proceeds.

## What's in the box

```
catalyst/
├── .claude-plugin/
│   └── plugin.json              # CC manifest: name, version, hook bindings
├── skills/catalyst/
│   ├── SKILL.md                 # router + 5-phase playbook + invariants
│   └── reference/               # 01-bootstrap … 05-tools, 06-troubleshooting
├── hooks/
│   ├── catalyst-block-native.py # tool-isolation: blocks native Read/Edit/Write
│   │                              while a build is active
│   └── catalyst-event-sink.sh   # event mirror — stubbed in v0.1, see below
├── .mcp.json                    # MCP server pointer (uses CATALYST_MCP_URL)
├── .env.example                 # config template
└── README.md
```

## Known issues / v0.1 limitations

- **Event-sink hook is a no-op.** During a build you won't see live
  ChatPane mirroring in the wizard portal. The build itself runs
  correctly and reload/cold-load history works because catalyst-mcp
  persists everything server-side. Live-mirror returns in v0.2 once
  the backend exposes a `/api/hooks/turn` endpoint and the hook becomes
  a thin curl POST.

- **Single shared org per backend.** The current backend assumes one
  user per deployment. Multi-tenant support (multiple orgs sharing one
  hosted backend) is on the roadmap; for now, each user runs their own
  backend.

- **Mac + Linux only.** Hooks are bash scripts and a Python script.
  Windows isn't supported in v0.1.

## Troubleshooting

If Claude Code says "MCP server unreachable":

1. Check your backend is up: `curl ${CATALYST_BACKEND_URL}/api/healthz`
2. Check the MCP server is up: `curl ${CATALYST_MCP_URL}` (expect 401)
3. Check `.env` URLs match what `start.sh` printed when you launched the backend.

If Claude Code shows "requires re-authorization. Use /mcp.":

- Type `/mcp` in Claude Code's chat input. Pick `catalyst-mcp` and
  re-authorize. This is a Claude Code MCP-client behavior, not a plugin
  bug; the `/mcp` command is the manual escape hatch.

## Development

This plugin is content-only — Markdown, JSON, two short hook scripts.
No build step. To iterate:

```sh
git clone https://github.com/buildwithcatalystai/catalyst.git
# edit files
/plugin reload catalyst   # in your Claude Code session
```

## License

MIT.
