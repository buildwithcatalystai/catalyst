#!/usr/bin/env python3
"""What the person SEES of the memory hook (2026-12-25; user: "checking with brain with some animation, once results
come: got update from brain, x facts and y expertise … how can we do this better").

What the hook adds to a message is read by Claude and never shown to the person. Three places show it:

- **While it checks**: Claude Code's own working line (``statusMessage`` on the hook's entry in hooks.json), and the
  terminal status line's spinner ("checking the Company Brain": ``checking`` below sets the record's ``inflight``).
- **When it answers**: one receipt line in the conversation (the hook's ``systemMessage``) and, in a terminal, the same
  words held on the status line for a few seconds, then counted in the session's tally (``done`` below).
- **On request**: ``/catalyst:brain`` prints what was handed over for the last messages, in full (``remember`` keeps
  them on this machine; ``last_text`` prints them).

The receipt says the honest outcome: what was handed over and under which area; a personal task; no answer in time; not
available. When there was nothing to add it says nothing. Never raises: the hook's own work must not depend on it.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

NAME = "Company Brain"
CHECKING = f"checking the {NAME}"
CHECKING_TTL_S = 6              # the hook itself is cut at 5 s: a spinner never outlives it by more than a moment
KEPT = 5                        # hand-overs kept per session for /catalyst:brain
MESSAGE_CHARS = 200
STATE = Path.home() / ".catalyst-claude" / "nudge"


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def receipt(got: Optional[Dict[str, Any]], asked: bool) -> Optional[Dict[str, Any]]:
    """What to tell the person about this message's check: ``{text, short, kind, facts, expertise}``, or None when there
    is nothing to say (the hook is off for them, the server was never asked, or it had nothing to add)."""
    if not asked:
        return None
    if got is None:
        text = f"{NAME}: no answer in time, so only the reminder was added"
        return {"text": text, "short": text, "kind": "late", "facts": 0, "expertise": 0}
    if not got.get("on"):
        return None
    if got.get("why"):
        text = f"{NAME}: not available just now, so only the reminder was added"
        return {"text": text, "short": text, "kind": "unavailable", "facts": 0, "expertise": 0}
    if not str(got.get("block") or "").strip():
        return None
    if str(got.get("kind") or "") == "personal":
        text = f"{NAME}: a personal task, so it pointed at your own page and open work"
        return {"text": text, "short": text, "kind": "personal", "facts": 0, "expertise": 0}
    ids = [str(i) for i in (got.get("ids") or []) if isinstance(i, str)]
    facts = sum(1 for i in ids if i.startswith("F"))
    expertise = sum(1 for i in ids if i.startswith("E"))
    stands = any(i.startswith("T") for i in ids)
    parts: List[str] = []
    if stands:
        parts.append("where it stands")
    if facts:
        parts.append(_count(facts, "fact", "facts"))
    if expertise:
        parts.append(f"{expertise} expertise")
    if not parts:
        return None
    label = str(got.get("topic") or "").strip()
    what = " · ".join(parts)
    text = f"{NAME}: {what}" + (f" · {label}" if label else "")
    short = f"{NAME}: {what}" + (f" · {label.split(' › ')[-1]}" if label else "")
    return {"text": text, "short": short, "kind": "handed", "facts": facts, "expertise": expertise}


def _record(session_id: str, fn) -> None:
    """The terminal status line's record of this session: the one writer is statusline_capture's."""
    try:
        import statusline_capture as SC
        SC._update(session_id, fn)
    except Exception:
        pass


def checking(session_id: str) -> None:
    """The status line spins "checking the Company Brain" until ``done`` (or a few seconds, whichever is first)."""
    if not session_id:
        return

    def _set(st: Dict[str, Any]) -> None:
        st["inflight"] = {"label": CHECKING, "at": int(time.time() * 1000), "ttl_s": CHECKING_TTL_S, "by": "brain"}

    _record(session_id, _set)


def done(session_id: str, note: Optional[Dict[str, Any]]) -> None:
    """The check is over: the spinner stops, the result is held on the status line and counted for the session."""
    if not session_id:
        return

    def _set(st: Dict[str, Any]) -> None:
        if (st.get("inflight") or {}).get("by") == "brain":
            st["inflight"] = None
        if not note:
            st["last_brain"] = None            # nothing to say about this message: the last one's result does not linger
            return
        st["last_brain"] = {"label": str(note.get("short") or ""), "at": int(time.time() * 1000),
                            "kind": str(note.get("kind") or "")}
        st["brain_facts"] = int(st.get("brain_facts") or 0) + int(note.get("facts") or 0)
        st["brain_expertise"] = int(st.get("brain_expertise") or 0) + int(note.get("expertise") or 0)

    _record(session_id, _set)


def _safe(session_id: str) -> str:
    return "".join(c for c in session_id if c.isalnum() or c in "-_")[:80] or "none"


def _handed_path(session_id: str, state: Optional[Path] = None) -> Path:
    return (state or STATE) / f"{_safe(session_id)}.handed.json"


def remember(session_id: str, message: str, got: Optional[Dict[str, Any]], note: Optional[Dict[str, Any]],
             secs: float, state: Optional[Path] = None) -> None:
    """Keep what this message was handed, on this machine, for ``/catalyst:brain``."""
    try:
        path = _handed_path(session_id, state)
        try:
            kept = json.loads(path.read_text()).get("last") or []
        except Exception:
            kept = []
        entry = {"at": int(time.time()), "message": " ".join(str(message or "").split())[:MESSAGE_CHARS],
                 "said": str((note or {}).get("text") or f"{NAME}: nothing to add for this message"),
                 "block": str((got or {}).get("block") or "") if (note or {}).get("kind") in ("handed", "personal") else "",
                 "secs": round(float(secs), 1)}
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"last": (kept + [entry])[-KEPT:]}))
        tmp.replace(path)
    except Exception:
        pass


def _newest(state: Optional[Path] = None) -> Optional[Path]:
    try:
        files = sorted((state or STATE).glob("*.handed.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        return files[0] if files else None
    except Exception:
        return None


def last_text(session_id: str = "", count: int = 3, state: Optional[Path] = None) -> str:
    """What the last messages of this tab were handed, newest last, as plain text."""
    session_id = session_id or str(os.environ.get("CLAUDE_CODE_SESSION_ID") or "")
    path = _handed_path(session_id, state) if session_id else None
    other = False
    if not path or not path.exists():
        path, other = _newest(state), bool(session_id)
    if not path:
        return (f"Nothing yet: the {NAME} has not been asked from this machine. It is asked on each message once the "
                "switch \"Bring memory into Claude Code\" is on in Wingman Preferences.")
    try:
        kept = json.loads(path.read_text()).get("last") or []
    except Exception:
        kept = []
    if not kept:
        return f"Nothing yet: the {NAME} has not been asked in this tab."
    out: List[str] = []
    if other:
        out.append("(This tab has nothing yet; this is the most recent tab that has.)")
    for e in kept[-max(1, count):]:
        when = time.strftime("%H:%M", time.localtime(int(e.get("at") or 0)))
        out.append(f"{when} · \"{e.get('message') or ''}\"")
        out.append(f"  {e.get('said') or ''} ({e.get('secs')} s)")
        block = str(e.get("block") or "").strip()
        if block:
            out.extend("  | " + ln for ln in block.splitlines())
        out.append("")
    return "\n".join(out).rstrip()
