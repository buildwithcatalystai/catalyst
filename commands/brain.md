---
description: What the Company Brain handed Claude for your last messages — the facts and expertise names the memory hook added, in full.
---

The user wants to see what Catalyst's memory hook added to their last messages. That text goes to Claude and is never shown to them, so this command prints it.

Run this ONE shell command with the native Bash tool (it is read-only, and reads a small file on this machine):

```
python3 "$(ls -d ~/.claude/plugins/cache/catalyst-aibuilder/catalyst/*/ 2>/dev/null | sort -V | tail -1)hooks/memory_nudge.py" --last
```

Then show the user what it printed, as it is: each message, the one line saying what the Company Brain gave, and under it the facts and expertise names that were handed over. Add nothing of your own, and do not look anything up.

- When it says nothing was asked yet: tell them the switch is "Bring memory into Claude Code" in Wingman Preferences, and that it starts with the next new session.
- When a message shows "no answer in time": the server was slow for that one message, and only the reminder was added.
