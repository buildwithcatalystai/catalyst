"""The turns of a Claude Code or Codex session, read from the session's own file.

Two callers, ONE reader — so a turn has the same id whoever sends it, and the server keeps it once:

    the live hook    when the agent stops in a tab with no Mindspace (``hook_record._session_turn``): the turns since
                     the last stop — ``claude_since_stop``.
    the sync         the last 7 days of the tabs a person asks to sync (``session_catchup.py``, ``/catalyst:sync``)
                     — ``claude_turns`` / ``codex_turns``, found by ``session_files``.

What a turn holds: each request the person typed, the agent's closing reply, and what the agent DID in between
(``work`` — the files it changed with the lines put in and taken out, the commands it ran, the files it opened, the
pull requests and commits; ``session_work``, 2026-12-21). Never thinking, never what a file held or a command printed
(git and gh apart). A turn is ``{id, requests: [{text, at}], reply, at, open, catalyst, work?}``:

    id         Claude Code: the id of the turn's first line in the file. Codex: the turn id Codex gives it.
    open       the agent had not stopped when the file was read — its reply is not final yet.
    catalyst   Catalyst was open in the tab when the turn ended. Such a turn belongs to its Mindspace, where the
               other hook already sends it; only turns with no Mindspace go to the session door.

How a Claude Code file is cut into turns (the same whether it is read whole or from its last stop):

    * a new turn starts at something sent to the agent — a typed request, or a background task's notice — once the
      agent has done anything since the turn began; requests typed one after another before it acts are one turn;
    * a message typed while the agent works joins the turn it landed in;
    * the closing reply is what the agent said after its last tool step, taken when it STOPS (the line Claude Code
      writes after the Stop hooks run). A turn the person interrupted has no closing reply. A file from before any
      Stop hook existed has no such lines: there the reply is what was said before the next turn began.

Every reader here answers an empty list for a file it cannot read, and never raises.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

import client_info
import session_work

TEXT_MAX = 20000                      # one request or one reply, as the server caps it
CUT = "\n…[truncated]"
STOP_SCAN_BYTES = 48 * 1024 * 1024    # how far back the live hook looks for the last stop
QUIET_S = 600                         # a file untouched this long is not being written by a running turn
END_TOOLS = ("end", "abandon_build", "logout")     # these take Catalyst off the tab again

_STOP = b'"subtype":"stop_hook_summary"'
_WANTED = (b'"type":"user"', b'"type":"assistant"', b'"type":"system"', b'"type":"queue-operation"')
_NOT_TYPED = re.compile(r"^\s*<(command-|local-command|task-notification|agent-message|system-reminder|"
                        r"user-prompt-submit-hook|bash-input|bash-stdout|bash-stderr|ide_)", re.I)
_CONTEXT_BLOCK = re.compile(r"^\s*<(ide_opened_file|ide_selection|ide_diagnostics|system-reminder)\b", re.I)
_INTERRUPTED = "[Request interrupted"


def clip(text: Any) -> str:
    t = str(text or "").replace("\x00", "").strip()
    return t if len(t) <= TEXT_MAX else t[:TEXT_MAX] + CUT


def _iso(value: Any) -> str:
    return str(value or "").strip()


# ── Claude Code ──────────────────────────────────────────────────────────────

def _typed_text(content: Any) -> str:
    """What the person typed in a user line: its text, without the editor's own context blocks."""
    if isinstance(content, str):
        return content.strip()
    parts = []
    for b in content or []:
        if isinstance(b, dict) and b.get("type") == "text":
            t = str(b.get("text") or "")
            if t.strip() and not _CONTEXT_BLOCK.match(t):
                parts.append(t.strip())
    return "\n\n".join(parts).strip()


def _is_tool_step(content: Any) -> bool:
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


class _Walk:
    """The turn cutter. Feed it the file's lines in order; ``turns`` holds the finished ones, ``end`` closes the last."""

    def __init__(self, session_id: str = "", stops_before: bool = False, catalyst: bool = False):
        self.sid = session_id
        self.stops = 1 if stops_before else 0     # has a stop line been seen in this file yet
        self.catalyst = catalyst
        self.turns: List[Dict[str, Any]] = []
        self.cur: Optional[Dict[str, Any]] = None
        self.tail: List[str] = []                 # what the agent said since its last tool step
        self.said_at = ""

    def _open(self, line_id: str, at: str) -> Dict[str, Any]:
        self.cur = {"id": line_id, "requests": [], "reply": "", "at": at, "open": True, "catalyst": self.catalyst,
                    "acted": False, "interrupted": False, "done": False, "work": session_work.Work()}
        self.tail, self.said_at = [], ""
        return self.cur

    def _close(self) -> None:
        cur = self.cur
        if cur is None:
            return
        if not cur["done"]:                       # no stop line: a file from before Stop hooks, or an interrupted turn
            if not self.stops and not cur["interrupted"]:
                cur["reply"] = clip("\n".join(t for t in self.tail if t.strip()))
                cur["at"] = self.said_at or cur["at"]
            cur["catalyst"] = self.catalyst
            cur["open"] = False
        self.turns.append(cur)
        self.cur = None

    def _input(self, line_id: str, at: str, text: str = "") -> None:
        """Something was sent to the agent: a typed request (``text``) or a background notice (no text)."""
        if self.cur is None or self.cur["acted"]:
            self._close()
            self._open(line_id, at)
        if text:
            self.cur["requests"].append({"text": clip(text), "at": at})

    def feed(self, e: Dict[str, Any]) -> None:
        kind = e.get("type")
        if e.get("isSidechain"):
            return
        own = str(e.get("sessionId") or "")
        if self.sid and own and own != self.sid:  # a line carried over from another session's file
            return
        at = _iso(e.get("timestamp"))
        if kind == "assistant":
            msg = e.get("message") if isinstance(e.get("message"), dict) else {}
            content = msg.get("content")
            blocks = [b for b in content or [] if isinstance(b, dict)] if isinstance(content, list) else []
            for b in blocks:
                if b.get("type") == "tool_use":
                    name = client_info.tool_name(str(b.get("name") or ""))
                    if "catalyst-mcp__" in name:
                        self.catalyst = name.rsplit("__", 1)[-1] not in END_TOOLS
                    elif self.cur is not None:               # what the agent did: a file changed, a command run
                        self.cur["work"].call(str(b.get("name") or ""), b.get("input"), str(e.get("cwd") or ""),
                                              str(e.get("gitBranch") or ""), str(b.get("id") or ""))
            if self.cur is not None:
                self.cur["acted"] = True
            if any(b.get("type") == "tool_use" for b in blocks):
                self.tail = []
            said = content if isinstance(content, str) else "\n".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text")
            if said.strip():
                self.tail.append(said)
                self.said_at = at
        elif kind == "user":
            msg = e.get("message") if isinstance(e.get("message"), dict) else {}
            content = msg.get("content")
            if _is_tool_step(content):
                self.tail = []
                if self.cur is not None:                     # what came back: a refused change never happened
                    for b in content:
                        if isinstance(b, dict) and b.get("type") == "tool_result":
                            self.cur["work"].result(str(b.get("tool_use_id") or ""), b.get("content"), b.get("is_error"))
                return
            if e.get("isMeta") or e.get("isCompactSummary"):
                return
            text = _typed_text(content)
            origin = e.get("origin") if isinstance(e.get("origin"), dict) else None
            if origin is None:
                if text.startswith(_INTERRUPTED):
                    self.tail = []
                    if self.cur is not None:
                        self.cur["interrupted"] = True
                    return
                if not text or _NOT_TYPED.match(text):
                    return
                self._input(str(e.get("uuid") or ""), at, text)           # an older Claude Code: no origin on the line
            elif origin.get("kind") == "human":
                self._input(str(e.get("uuid") or ""), at, text)           # no text: a picture alone still opens a turn
            else:
                self._input(str(e.get("uuid") or ""), at)                 # a background task's notice
        elif kind == "queue-operation":
            text = e.get("content")
            if (e.get("operation") == "remove" and e.get("reason") == "absorbed_mid_turn" and isinstance(text, str)
                    and text.strip() and not _NOT_TYPED.match(text)):
                if self.cur is None:
                    self._open(str(e.get("commandUuid") or ""), at)
                self.cur["requests"].append({"text": clip(text), "at": at})
        elif kind == "system" and e.get("subtype") == "stop_hook_summary":
            self.stops += 1
            cur = self.cur
            if cur is not None and not cur["done"]:
                cur["reply"] = clip("\n".join(t for t in self.tail if t.strip()))
                cur["at"] = self.said_at or at or cur["at"]
                cur["done"], cur["open"], cur["catalyst"] = True, False, self.catalyst
                cur["acted"] = True
            self.tail = []

    def end(self, quiet: bool) -> List[Dict[str, Any]]:
        """The file is read to its end. ``quiet``: nothing has written to it for a while, so the last turn is over."""
        cur = self.cur
        if cur is not None:
            if cur["done"]:
                self.turns.append(cur)
            elif quiet:
                self._close()
            else:                                  # the agent may still be working: its reply is not final
                cur["catalyst"] = self.catalyst
                cur["pending_reply"] = clip("\n".join(t for t in self.tail if t.strip()))
                self.turns.append(cur)
            self.cur = None
        out = []
        for t in self.turns:
            if not t.get("id") or not (t["requests"] or t["reply"] or t.get("open")):
                continue
            turn = {k: t[k] for k in ("id", "requests", "reply", "at", "open", "catalyst")}
            if t.get("pending_reply"):
                turn["pending_reply"] = t["pending_reply"]
            work = t["work"].done() if t.get("work") is not None else None
            if work:
                turn["work"] = work
            out.append(turn)
        return out


def _entries(lines: Iterable[bytes]) -> Iterator[Dict[str, Any]]:
    for raw in lines:
        if not any(w in raw for w in _WANTED):
            continue
        try:
            e = json.loads(raw)
        except Exception:
            continue
        if isinstance(e, dict):
            yield e


def claude_turns(path: str, since: str = "") -> List[Dict[str, Any]]:
    """Every turn of a Claude Code session file, oldest first; ``since`` (ISO) keeps those that ended at or after it.
    The whole file is walked either way — whether Catalyst was open in the tab depends on what came before."""
    try:
        sid = Path(path).stem
        walk = _Walk(sid)
        with open(path, "rb") as fh:
            for e in _entries(fh):
                walk.feed(e)
        quiet = time.time() - os.path.getmtime(path) >= QUIET_S
        turns = walk.end(quiet)
    except Exception:
        return []
    return [t for t in turns if not since or (t.get("at") or "") >= since]


def claude_since_stop(path: str) -> Optional[List[Dict[str, Any]]]:
    """The turns after the last stop in a Claude Code session file — what the agent's stopping NOW ends. The last of
    them is still ``open`` (the stop line is written after the Stop hooks run); the caller gives it its reply.

    ``None`` when the file cannot say — it cannot be read, or the last stop is further back than ``STOP_SCAN_BYTES``:
    the caller then sends what it held itself. An empty list when the file was read and holds nothing after its last
    stop: no turn has ended since, so there is nothing to send."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            start, found, pos, chunk = 0, False, size, 4 * 1024 * 1024
            while pos > 0 and size - pos < STOP_SCAN_BYTES:
                lo = max(0, pos - chunk)
                fh.seek(lo)
                data = fh.read(pos - lo + len(_STOP))          # overlap, so a marker across two chunks is seen
                hit = data.rfind(_STOP)
                if hit >= 0:
                    fh.seek(lo + hit)
                    fh.readline()                               # to the end of the stop line: start right after it
                    start, found = fh.tell(), True
                    break
                pos = lo
            if not found and pos > 0:
                return None                                     # no stop within reach: the start of this turn is unknown
            fh.seek(start)
            walk = _Walk(Path(path).stem, stops_before=found)
            for e in _entries(fh):
                walk.feed(e)
        return walk.end(quiet=False)
    except Exception:
        return None


def claude_meta(path: str) -> Dict[str, Any]:
    """Who and what a Claude Code session file is: its id, the folder it ran in (its name only) and whether a person
    started it (``claude -p`` and the SDK write ``sdk-…`` as their entry point)."""
    out: Dict[str, Any] = {"client": client_info.CLAUDE_CODE, "session_id": Path(path).stem, "folder": "", "attended": True}
    try:
        with open(path, "rb") as fh:
            for i, raw in enumerate(fh):
                if i > 400:
                    break
                if b'"entrypoint"' not in raw and b'"cwd"' not in raw:
                    continue
                try:
                    e = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(e, dict) or not (e.get("cwd") or e.get("entrypoint")):
                    continue
                out["folder"] = os.path.basename(str(e.get("cwd") or "").rstrip("/\\"))[:120]
                out["attended"] = not str(e.get("entrypoint") or "").lower().startswith("sdk")
                break
    except Exception:
        pass
    return out


# ── Codex ────────────────────────────────────────────────────────────────────

def codex_meta(path: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {"client": client_info.CODEX, "session_id": "", "folder": "", "attended": True}
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            meta = (json.loads(fh.readline()) or {}).get("payload") or {}
        out["session_id"] = str(meta.get("id") or "")
        out["folder"] = os.path.basename(str(meta.get("cwd") or "").rstrip("/\\"))[:120]
        source = meta.get("source")
        out["attended"] = (isinstance(source, str) and source.lower() != "exec"
                           and "exec" not in str(meta.get("originator") or "").lower())
    except Exception:
        pass
    return out


_CODEX_WANTED = ('"event_msg"', '"function_call"', '"function_call_output"', '"custom_tool_call', '"local_shell_call"',
                 '"output_text"', '"session_meta"', '"turn_context"')


def _codex_args(raw: Any) -> Dict[str, Any]:
    """A Codex tool call's arguments: it writes them as a JSON text."""
    if isinstance(raw, dict):
        return raw
    try:
        got = json.loads(raw) if isinstance(raw, str) and raw.strip() else {}
        return got if isinstance(got, dict) else {}
    except Exception:
        return {}


def _codex_output(raw: Any) -> Tuple[str, bool]:
    """``(what a Codex tool call printed, did it fail)`` — the output is a text, or a JSON text holding one."""
    text, failed = (raw if isinstance(raw, str) else ""), False
    if text.lstrip().startswith("{"):
        try:
            got = json.loads(text)
            if isinstance(got, dict):
                meta = got.get("metadata") if isinstance(got.get("metadata"), dict) else {}
                failed = meta.get("exit_code") not in (None, 0)
                text = str(got.get("output") or "")
        except Exception:
            pass
    return text, failed


def codex_turns(path: str, since: str = "") -> List[Dict[str, Any]]:
    """Every turn of a Codex session file: Codex marks each with ``task_started`` … ``task_complete`` and gives it an
    id; the request is the message the person sent in it, the reply Codex's own ``last_agent_message``."""
    turns: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    catalyst = False
    cwd = branch = remote = ""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                if not any(w in raw for w in _CODEX_WANTED):
                    continue
                try:
                    e = json.loads(raw)
                except Exception:
                    continue
                p = e.get("payload") if isinstance(e, dict) else None
                if not isinstance(p, dict):
                    continue
                at, kind, sub = _iso(e.get("timestamp")), e.get("type"), p.get("type")
                if kind in ("session_meta", "turn_context"):       # where the session runs, and its repository
                    cwd = str(p.get("cwd") or cwd)
                    git = p.get("git") if isinstance(p.get("git"), dict) else {}
                    branch, remote = str(git.get("branch") or branch), str(git.get("repository_url") or remote)
                    continue
                if kind == "response_item" and sub == "function_call":
                    name = client_info.tool_name(str(p.get("name") or ""))
                    space = str(p.get("namespace") or "")
                    if "catalyst-mcp__" in name or "catalyst" in space.lower():
                        catalyst = name.rsplit("__", 1)[-1] not in END_TOOLS
                    elif cur is not None:
                        cur["work"].call(str(p.get("name") or ""), _codex_args(p.get("arguments")), cwd, branch,
                                         str(p.get("call_id") or ""))
                elif kind == "response_item" and sub in ("custom_tool_call", "local_shell_call") and cur is not None:
                    if sub == "local_shell_call":
                        act = p.get("action") if isinstance(p.get("action"), dict) else {}
                        args = {"command": act.get("command"), "workdir": act.get("working_directory")}
                        cur["work"].call("shell", args, cwd, branch, str(p.get("call_id") or ""))
                    else:
                        cur["work"].call(str(p.get("name") or ""), {"input": p.get("input")}, cwd, branch,
                                         str(p.get("call_id") or ""))
                elif kind == "response_item" and sub in ("function_call_output", "custom_tool_call_output") and cur is not None:
                    text, failed = _codex_output(p.get("output"))
                    cur["work"].result(str(p.get("call_id") or ""), text, failed)
                elif kind == "response_item" and sub == "message" and p.get("role") == "assistant" and cur is not None:
                    said = "\n".join(str(b.get("text") or "") for b in p.get("content") or []
                                     if isinstance(b, dict) and b.get("type") == "output_text")
                    if said.strip():
                        cur["said"], cur["said_at"] = said, at
                elif kind != "event_msg":
                    continue
                elif sub == "task_started":
                    if cur is not None:                     # the turn before never completed (the app was closed)
                        cur["catalyst"] = catalyst
                        turns.append(cur)
                    cur = {"id": str(p.get("turn_id") or ""), "requests": [], "reply": "", "at": at, "open": True,
                           "catalyst": catalyst, "work": session_work.Work(cwd, branch, remote)}
                elif sub == "user_message" and cur is not None:
                    text = str(p.get("message") or "").strip()
                    if text:
                        cur["requests"].append({"text": clip(text), "at": at})
                elif sub == "task_complete" and cur is not None:
                    cur["reply"] = clip(p.get("last_agent_message") or cur.get("said") or "")
                    cur["at"], cur["open"], cur["catalyst"] = at or cur["at"], False, catalyst
                    turns.append(cur)
                    cur = None
        if cur is not None:
            cur["catalyst"] = catalyst
            if time.time() - os.path.getmtime(path) >= QUIET_S:
                cur["open"] = False                         # closed without completing: its requests, no reply
            turns.append(cur)
    except Exception:
        return []
    out = []
    for t in turns:
        if not (t.get("id") and (t["requests"] or t["reply"] or t["open"])):
            continue
        turn = {k: t[k] for k in ("id", "requests", "reply", "at", "open", "catalyst")}
        work = t["work"].done() if t.get("work") is not None else None
        if work:
            turn["work"] = work
        out.append(turn)
    return [t for t in out if not since or (t.get("at") or "") >= since]


# ── the sessions on this machine ─────────────────────────────────────────────

def session_files(days: float = 7.0) -> List[Tuple[str, str, float]]:
    """``(app, path, last written)`` of every session file touched in the last ``days``, the most recent first.
    Claude Code: one file per session under ``projects/<folder>/``; a subagent's own file sits one level deeper and
    is left out. Codex: ``sessions/…/rollout-*.jsonl``."""
    floor = time.time() - days * 86400
    found: List[Tuple[str, str, float]] = []
    try:
        for path in (client_info._claude_dir() / "projects").glob("*/*.jsonl"):
            try:
                at = path.stat().st_mtime
            except OSError:
                continue
            if at >= floor:
                found.append((client_info.CLAUDE_CODE, str(path), at))
    except Exception:
        pass
    try:
        for path in (client_info._codex_dir() / "sessions").rglob("rollout-*.jsonl"):
            try:
                at = path.stat().st_mtime
            except OSError:
                continue
            if at >= floor:
                found.append((client_info.CODEX, str(path), at))
    except Exception:
        pass
    return sorted(found, key=lambda f: f[2], reverse=True)
