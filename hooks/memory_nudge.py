#!/usr/bin/env python3
"""Catalyst's memory on every message — the UserPromptSubmit hook.

Two things it can add before Claude reads a message:

1. **The memory hook (2026-12-25).** User: "for every message hook runs with preconfigured timeout, goes to backend,
   checks for the flag, runs model and non-model of facts and expertise. if switched off, return empty" · "same facts or
   expertise name should not be reinjected". The hook asks Catalyst (``POST /api/events/memory``, the sign-in token this
   machine already holds). For a person who turned it on (Wingman Preferences → "Bring memory into Claude Code") the
   server answers with a ready block: the area or project the message is about, the closest facts of their own memory
   and the names of the expertise that cover it. The ids it showed are kept per session and sent with the next call, so
   nothing is handed over twice; they are cleared when the conversation is compacted (what was shown left the context).
   A person who has it off is only asked about: the hook sends ``probe`` and no message text until the server says on.
2. **The one-line nudge (2026-12-22)**, as before, whenever the server says off, is not reached within the timeout, or
   answers with an error: Claude is told what Catalyst knows and picks the tools itself.

- The first message of a session (and the first after a compaction) also gets the fuller note with the tool names.
- Skipped: a message under 12 characters, a slash command, a ``!`` shell line, a ``#`` note, a machine where nobody ever
  signed in to Catalyst. A session a script started is never sent to the server (it keeps the one-line nudge).
- What the person sees of it (0.1.155; ``brain_status.py``): Claude Code's working line while the hook runs
  ("Checking the Company Brain…", ``statusMessage`` in hooks.json), one receipt line in the conversation when it handed
  something over (``systemMessage``; ``CATALYST_MEMORY_HOOK_RECEIPT=0`` turns it off on a machine), the same on the
  terminal status line, and ``/catalyst:brain`` for what was handed in full (``--last``).
- The whole server exchange has ONE budget, ``CATALYST_MEMORY_HOOK_TIMEOUT_S`` (default 3 s; the hook's own limit in
  hooks.json is 5 s). Prints only the hook's JSON; always exits 0.
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from urllib import error as urlerror
from urllib import request as urlrequest

STATE = Path.home() / ".catalyst-claude" / "nudge"
SIGNED_IN = Path.home() / ".claude" / "state" / "catalyst-events-jwt.json"
MIN_CHARS = 12
MESSAGE_CHARS = 2000            # the head of the message is what it is about
SEEN_MAX = 400                  # the newest ids a session was shown
TIMEOUT_S = 4.0                 # the hook itself may run 5 s (hooks.json); a slow first answer after a server restart fits in 4
TIMEOUT_MIN_S, TIMEOUT_MAX_S = 0.5, 4.5

# Claude Code wraps things around what a person types — the file open in their editor, the lines they selected, a reminder
# from the app. They are not the message: left in, Catalyst searched for the wrapper's words (0.1.153: "how is
# reachability going?" arrived behind an opened-file note and found nothing). Pasted text is theirs to bring, so it stays,
# after their own words. The server applies the same rule; taking them out here keeps a long selection from pushing the
# person's words past the length that is sent.
_WRAPPERS = ("ide_opened_file", "ide_selection", "ide_diagnostics", "system-reminder", "command-name", "command-message",
             "command-args", "local-command-stdout", "local-command-stderr", "user-prompt-submit-hook", "catalyst")
_WRAPPED = re.compile(r"<(" + "|".join(_WRAPPERS) + r")\b[^>]*>.*?</\1\s*>", re.S | re.I)
_CUT_WRAPPER = re.compile(r"<(" + "|".join(_WRAPPERS) + r")\b[^>]*>.*$", re.S | re.I)
_PASTED = re.compile(r"<pasted_content\b[^>]*>(.*?)(?:</pasted_content[^>]*>|$)", re.S | re.I)


def own_words(message: Any) -> str:
    """What the person typed, without what the app wrapped around it; pasted text follows their own words."""
    raw = _WRAPPED.sub(" ", str(message or ""))
    pasted = " ".join(" ".join(m.split()) for m in _PASTED.findall(raw))
    own = " ".join(_CUT_WRAPPER.sub(" ", _PASTED.sub(" ", raw)).split())
    return (own + (" " + pasted if pasted else "")).strip()


LINE = ("Catalyst knows their company — its business, its engineering and its expertise. If that bears on this message, "
        "check it first (recall, search, topics, read_org_skill) and bring the insight and expertise that moves the work "
        "forward; skip it when the task stands on its own.")

NOTE = ("Catalyst is their Company Brain: what their company knows — its business (what is happening, what was decided, "
        "who owes what), its engineering (how the systems work, why they were built that way, what their coding sessions "
        "learned) and its expertise (how work is done here, and who holds it).\n"
        "Before answering anything about their work, business or code, check what it holds — even when they don't ask:\n"
        "- recall (facts, views and open work, by meaning and by words) · search (pages, conversations, coding sessions, "
        "expertise) · topics (the company's areas and projects, and who is responsible) · whois (a person) · documents · "
        "read_org_skill (open an expertise and follow it).\n"
        "- They are the Catalyst tools named …coding_workspace__recall and so on; when one is not loaded yet, load it with "
        "ToolSearch \"+coding_workspace recall\".\n"
        "Use what fits and say it as what you know; when nothing bears on the message, leave it.")


def _safe(session_id: str) -> str:
    return "".join(c for c in session_id if c.isalnum() or c in "-_")[:80] or "none"


def _marker(session_id: str) -> Path:
    return STATE / f"{_safe(session_id)}.noted"


def _shown_path(session_id: str) -> Path:
    return STATE / f"{_safe(session_id)}.json"


def _switch_path() -> Path:
    return STATE / "switch.json"


def _read(path: Path) -> Dict[str, Any]:
    try:
        got = json.loads(path.read_text())
        return got if isinstance(got, dict) else {}
    except Exception:
        return {}


def _write(path: Path, doc: Dict[str, Any]) -> None:
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(doc))
        tmp.replace(path)
    except Exception:
        pass                           # best effort: a fact may be shown once more


def _post(url: str, token: str, body: Dict[str, Any], timeout: float) -> Optional[Dict[str, Any]]:
    """The server's answer, or None when it was not reached in time or refused the call."""
    req = urlrequest.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                             headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            got = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
            return got if isinstance(got, dict) else None
    except (urlerror.HTTPError, urlerror.URLError, OSError, ValueError):
        return None
    except Exception:
        return None


def _door() -> Optional[Dict[str, Any]]:
    """Where to ask and with what: the server's address, this machine's sign-in token, the time budget. None when
    nobody is signed in here (or the token has ended): the one-line nudge stands."""
    try:
        import hook_record as HR
        creds = HR._read_events_jwt() or {}
        token = str(creds.get("events_jwt") or "").strip()
        if not token or HR._token_expired(creds):
            return None
        try:
            budget = float(HR._resolve_config("CATALYST_MEMORY_HOOK_TIMEOUT_S", str(TIMEOUT_S)) or TIMEOUT_S)
        except ValueError:
            budget = TIMEOUT_S
        return {"url": HR._resolve_backend_url().rstrip("/") + "/api/events/memory", "token": token,
                "budget": min(TIMEOUT_MAX_S, max(TIMEOUT_MIN_S, budget))}
    except Exception:
        return None


def _a_person(event: Dict[str, Any]) -> bool:
    """False for a session a script started: its prompts are not a person's words, and no model is spent on them."""
    try:
        import client_info
        return bool(client_info.attended(event))
    except Exception:
        return True


def _app(event: Dict[str, Any]) -> str:
    try:
        import client_info
        return str(client_info.which(event))
    except Exception:
        return "claude_code"


def ask(prompt: str, session_id: str, event: Dict[str, Any], *, door: Optional[Dict[str, Any]] = None,
        post: Optional[Callable[..., Optional[Dict[str, Any]]]] = None,
        on_ask: Optional[Callable[[], None]] = None) -> Optional[Dict[str, Any]]:
    """What Catalyst hands this message: the server's answer (``{"on": false}`` when the person has it off), or None when
    it could not be asked in time. A person not known to have it on is first asked about with no message text.
    ``on_ask`` is called once, right before the message itself is sent (never for a person who has it off)."""
    door = door or _door()
    if not door:
        return None
    post = post or _post
    end = time.monotonic() + float(door["budget"])
    client = {"client": _app(event), "session_id": session_id}

    def left() -> float:
        return end - time.monotonic()

    if not _read(_switch_path()).get("on"):
        got = post(door["url"], door["token"], {"probe": True, "client": client}, max(0.1, left()))
        if got is None:
            return None
        if not got.get("on"):
            return {"on": False}
        _write(_switch_path(), {"on": True, "at": int(time.time())})
        if left() < 0.3:
            return None                # it is on, but this message's time is spent: the next one gets its facts
    shown = _read(_shown_path(session_id))
    seen = [s for s in (shown.get("seen") or []) if isinstance(s, str)][-SEEN_MAX:]
    if on_ask:
        try:
            on_ask()
        except Exception:
            pass
    got = post(door["url"], door["token"], {"message": prompt[:MESSAGE_CHARS], "seen": seen, "client": client,
                                            "last_topic": str(shown.get("last_topic") or "")}, max(0.1, left()))
    if got is None:
        return None
    if not got.get("on"):
        _write(_switch_path(), {"on": False, "at": int(time.time())})
        return {"on": False}
    ids = [s for s in (got.get("ids") or []) if isinstance(s, str)]
    if ids or got.get("topic"):
        _write(_shown_path(session_id), {"seen": (seen + [i for i in ids if i not in seen])[-SEEN_MAX:],
                                         "last_topic": str(got.get("topic") or shown.get("last_topic") or "")})
    return got


def context_of(got: Optional[Dict[str, Any]], first: bool) -> str:
    """What is added to this message: the server's block when the person has the memory hook on; nothing when it is on
    and there is nothing to add; else the one-line nudge. The first message of a session always carries the fuller note."""
    if got and got.get("on") and not got.get("why"):
        block = str(got.get("block") or "").strip()
        return "\n\n".join(x for x in (NOTE if first else "", block) if x)
    return NOTE if first else LINE


def context_for(prompt: str, session_id: str, event: Dict[str, Any], first: bool, *,
                asker: Optional[Callable[..., Optional[Dict[str, Any]]]] = None) -> str:
    got = (asker or ask)(prompt, session_id, event) if _a_person(event) else None
    return context_of(got, first)


def _receipt_on() -> bool:
    """The receipt line in the conversation: on unless this machine turned it off (CATALYST_MEMORY_HOOK_RECEIPT=0)."""
    try:
        import hook_record as HR
        return str(HR._resolve_config("CATALYST_MEMORY_HOOK_RECEIPT", "1") or "1").strip().lower() not in ("0", "off", "false", "no")
    except Exception:
        return True


def handed(prompt: str, session_id: str, event: Dict[str, Any], first: bool, *,
           asker: Optional[Callable[..., Optional[Dict[str, Any]]]] = None) -> Dict[str, str]:
    """This message's hand-over: ``context`` for Claude and ``receipt`` for the person (one line saying what the Company
    Brain gave; empty when it was not asked or had nothing to add). While the server is asked the terminal status line
    shows it; what was handed is kept on this machine for ``/catalyst:brain``."""
    try:
        import brain_status as BS
    except Exception:
        BS = None
    status_line = BS is not None and _app(event) == "claude_code"
    asked = {"yes": False, "at": 0.0}

    def _on_ask() -> None:
        asked["yes"], asked["at"] = True, time.monotonic()
        if status_line:
            BS.checking(session_id)

    got = (asker or ask)(prompt, session_id, event, on_ask=_on_ask) if _a_person(event) else None
    note = None
    if BS is not None and asked["yes"]:
        try:
            note = BS.receipt(got, True)
            if status_line:
                BS.done(session_id, note)
            BS.remember(session_id, prompt, got, note, time.monotonic() - asked["at"], state=STATE)
        except Exception:
            note = None
    return {"context": context_of(got, first), "receipt": str((note or {}).get("text") or "")}


def main(stream=None, argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--last" in argv:               # /catalyst:brain: what the last messages of this tab were handed
        try:
            import brain_status as BS
            sys.stdout.write(BS.last_text(state=STATE) + "\n")
        except Exception as exc:
            sys.stdout.write(f"Could not read what was handed over: {type(exc).__name__}\n")
        return 0
    try:
        event: Dict[str, Any] = json.loads((stream or sys.stdin).read() or "{}")
    except Exception:
        return 0
    session_id = str(event.get("session_id") or "")
    if str(event.get("hook_event_name") or "") == "PreCompact":
        for path in (_marker(session_id), _shown_path(session_id)):      # what was noted and shown left the context
            try:
                path.unlink()
            except Exception:
                pass
        return 0
    prompt = own_words(event.get("prompt"))
    if len(prompt) < MIN_CHARS or prompt[:1] in "/!#" or not SIGNED_IN.exists():
        return 0
    first = not _marker(session_id).exists()
    if first:
        try:
            STATE.mkdir(parents=True, exist_ok=True)
            _marker(session_id).write_text("1")
        except Exception:
            pass                       # best effort: the fuller note may come once more
    got = handed(prompt, session_id, event, first)
    out: Dict[str, Any] = {}
    if got["context"]:
        out["hookSpecificOutput"] = {"hookEventName": "UserPromptSubmit",
                                     "additionalContext": f"<catalyst>\n{got['context']}\n</catalyst>"}
    if got["receipt"] and _receipt_on():
        out["systemMessage"] = "\u26a1 " + got["receipt"]
    if out:
        sys.stdout.write(json.dumps(out))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(0)
