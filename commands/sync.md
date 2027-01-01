---
description: Sync a tab's past into Catalyst — pick which of your Claude Code or Codex tabs of the last 7 days to send; only what Catalyst does not hold yet.
---

The user wants some of their recent coding tabs caught up in Catalyst's memory. Nothing syncs by itself: they choose, tab by tab. A tab here is a Claude Code or Codex session that ran with no Mindspace. What is sent for a chosen tab, for its last 7 days: the requests they typed, the assistant's closing replies, and what the assistant did in between — the repository and branch, each file it changed with the lines put in and taken out, the commands it ran, the files it opened, the commits and pull requests. Never its thinking, never what a file held or a command printed (git and gh apart), never the lines of a file that holds secrets. Only what Catalyst does not already hold is sent, so syncing a tab twice sends nothing twice.

**1. Show them their tabs.** Run this ONE shell command with the native Bash tool (it sends nothing):

```
python3 "$(ls -d ~/.claude/plugins/cache/catalyst-aibuilder/catalyst/*/ 2>/dev/null | sort -V | tail -1)hooks/session_catchup.py" --list
```

Show the list as it comes — number, tab name, folder, when it was last worked in, how many turns, and whether Catalyst already has them — without the ids. If the output is a single sentence instead of a list (no sign-in, memory off for them, nothing to sync), tell them that in one line and stop.

**2. Ask which tabs.** One short question: which ones should be synced — numbers from the list, "this tab", or "all". If they already named the tab when they ran the command, do not ask again. Never choose for them.

**3. Sync what they chose.** Run it with the ids of the chosen tabs from the list (comma-separated), or `this`, or `all`:

```
python3 "$(ls -d ~/.claude/plugins/cache/catalyst-aibuilder/catalyst/*/ 2>/dev/null | sort -V | tail -1)hooks/session_catchup.py" --now --only <ids>
```

It works in the background and returns at once. Wait about fifteen seconds, then read what it did:

```
python3 "$(ls -d ~/.claude/plugins/cache/catalyst-aibuilder/catalyst/*/ 2>/dev/null | sort -V | tail -1)hooks/session_catchup.py" --status
```

Tell them in at most four lines: which tabs were synced, how many turns were sent and how many Catalyst already had; then how far memory is with reading it — the status says, per tab, how many days of it are read, and the time left — or that the sending is still running (a long tab; ask again in a minute); or the one sentence it gave (no sign-in → open Catalyst once with `/catalyst`; memory off for them; Catalyst unreachable → ask again later). Sending takes seconds; memory then reads a synced tab a day at a time, starting within a minute, after today's work.

When they later ask how the sync is going, run the `--status` command again and give them the same two things: days read of days sent for each tab, and the time left.

Say nothing about files, paths, ids or tools.
