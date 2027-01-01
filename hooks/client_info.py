"""Which app this hook is running in — Claude Code or Codex — and who and what the session is.

Codex runs the same ``hooks/hooks.json`` with the same event JSON, so one set of hooks serves both.
The differences live HERE and nowhere else (checked against Codex 0.148's real payloads):

    tool names     Codex writes our server as ``mcp__catalyst_mcp__<tool>`` (underscore); Claude Code as
                   ``mcp__plugin_catalyst_catalyst-mcp__<tool>``; the Claude desktop app as an id,
                   ``mcp__<id>__<tool>``. ``tool_name`` gives every hook the hyphen form.
    transcript     Codex's rollout file holds ``{type, payload}`` lines, not Claude's ``{message: …}``.
                   ``rollout_turn`` reads them.
    session name   Claude Code: ``~/.claude/sessions/<pid>.json`` (the live tab, renames included), else the
                   title lines in the transcript. Codex: the ``threads`` table, else ``session_index.jsonl``.
    login          Claude Code: ``oauthAccount`` in ``~/.claude.json``. Codex: the claims inside the id token
                   in ``auth.json``. Only the email and the account id are read; no token leaves the machine.

    started by      a person, or a script (``claude -p``, ``codex exec``)? Claude Code: the live tab's ``kind``, else
                   its environment. Codex: ``source`` on the transcript's first line. ``attended``.
    closing reply  what the agent said last in a turn. Both apps hand it to the Stop hook; an older Claude Code
                   does not, so it is read from the end of the transcript. ``closing_reply``.

The session id comes with every hook event in both apps. The names and the login live in files neither
app documents, so every reader here answers "" when a file is missing or has changed, and never raises.
"""
from __future__ import annotations

import base64
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

CLAUDE_CODE = "claude_code"
CODEX = "codex"
NAME_CHARS = 200
_TAIL_BYTES = 1_000_000        # Claude Code writes the title again every few lines; the end of the file is enough


def which(event: Dict[str, Any]) -> str:
    """``codex`` | ``claude_code``. Codex marks every turn with a ``turn_id`` and names its transcript
    ``rollout-…``; Claude Code does neither."""
    name = os.path.basename(str(event.get("transcript_path") or ""))
    return CODEX if event.get("turn_id") or name.startswith("rollout-") else CLAUDE_CODE


OUR_SERVER = "catalyst-mcp"
_WORKSPACE = "coding_workspace__"
# Tool names only Catalyst has: seeing one tells us which server is ours, whatever the app called it.
_OURS_ALONE = frozenset({
    "open_scratchpad", "ensure_auth", "focus_on_expertise", "switch_mindspace", "list_mindspaces", "share_mindspace",
    "start_app_building", "start_spec", "start_analysis", "abandon_build", "recall_mindspace_history",
    "recall_coding_history", "announce_build_plan", "complete_build",
})
_SERVERS_PATH = Path.home() / ".claude" / "state" / "catalyst-mcp-servers.json"
_SERVERS_KEPT = 20


def _our_servers() -> Dict[str, str]:
    """The server names this computer has seen Catalyst's tools under (name → when first seen)."""
    try:
        doc = json.loads(_SERVERS_PATH.read_text(encoding="utf-8"))
        rows = doc.get("servers") if isinstance(doc, dict) else None
        return {str(k): str(v) for k, v in rows.items()} if isinstance(rows, dict) else {}
    except Exception:
        return {}


def _remember_server(server: str) -> None:
    """Keep ``server`` as one of ours. Never raises: a hook must not fail because a note could not be written."""
    try:
        rows = _our_servers()
        if server in rows:
            return
        rows[server] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if len(rows) > _SERVERS_KEPT:
            rows = dict(sorted(rows.items(), key=lambda kv: kv[1])[-_SERVERS_KEPT:])
        _SERVERS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _SERVERS_PATH.with_name(_SERVERS_PATH.name + ".%d.tmp" % os.getpid())
        tmp.write_text(json.dumps({"servers": rows}), encoding="utf-8")
        os.replace(tmp, _SERVERS_PATH)
    except Exception:
        pass


def tool_name(name: str) -> str:
    """The tool's name with our server spelled ``catalyst-mcp``, as every other check in the hooks expects.

    Codex writes the server ``catalyst_mcp``. The Claude desktop app names every remote server by an id
    (``mcp__98c614ab-…__ensure_auth``, 2026-12-30), so there the hooks never saw a Catalyst tool: the sign-in the
    hooks need was not kept and a tab was never tied to its Mindspace. A server is ours when one of its tools is in
    Catalyst's workspace (``coding_workspace__…``) or carries a name only Catalyst has; it is remembered then, so
    its plainly named tools (``end``, ``logout``, ``health_check``) are ours as well."""
    name = name or ""
    if not name.startswith("mcp__"):
        return name
    name = name.replace("catalyst_mcp__", "catalyst-mcp__", 1)
    if OUR_SERVER + "__" in name:
        return name
    server, _, bare = name[len("mcp__"):].partition("__")
    if not server or not bare:
        return name
    if bare.startswith(_WORKSPACE) or bare in _OURS_ALONE:
        _remember_server(server)
    elif server not in _our_servers():
        return name
    return "mcp__%s__%s" % (OUR_SERVER, bare)


def info(event: Dict[str, Any]) -> Dict[str, str]:
    """What travels with every synced message: the app, the session's id and name, and who is signed in to it."""
    app = which(event)
    sid = str(event.get("session_id") or "").strip()
    email, account = codex_login() if app == CODEX else claude_login()
    name = codex_session_name(sid) if app == CODEX else claude_session_name(sid, str(event.get("transcript_path") or ""))
    return {"client": app, "session_id": sid, "session_name": " ".join(name.split())[:NAME_CHARS],
            "account_email": email, "account_id": account}


def started_in(event: Dict[str, Any]) -> str:
    """The name of the folder the session was started in, read from its own file ('' when it cannot say)."""
    path = str(event.get("transcript_path") or "")
    if not path or not os.path.isfile(path):
        return ""
    try:
        import session_turns                      # imported here: that module imports this one
        meta = session_turns.codex_meta(path) if which(event) == CODEX else session_turns.claude_meta(path)
        return str(meta.get("folder") or "")
    except Exception:
        return ""


def session_info(event: Dict[str, Any]) -> Dict[str, Any]:
    """``info`` plus what a session with no Mindspace also sends: the folder it runs in (its name only, never the
    path) and whether a person started it. The folder is where the session STARTED — its own file says — not where the
    shell stands when the agent stops: a ``cd`` mid-session must not move the tab to another folder (what the person
    keeps out is a folder by name, and a sync of the tab's past names the starting folder too)."""
    folder = started_in(event) or os.path.basename(str(event.get("cwd") or "").rstrip("/\\"))
    return {**info(event), "folder": folder[:120], "attended": attended(event)}


def attended(event: Dict[str, Any]) -> bool:
    """False for a session a script started (``claude -p``, ``codex exec``): its prompts are not a person's words.
    Unknown reads as True — the server drops timer-fired prompts as well."""
    if which(event) == CODEX:
        try:
            with open(str(event.get("transcript_path") or ""), encoding="utf-8", errors="replace") as fh:
                meta = json.loads(fh.readline()).get("payload") or {}
        except Exception:
            return True
        return str(meta.get("source") or "").lower() != "exec" and "exec" not in str(meta.get("originator") or "").lower()
    kind = str(_claude_live(str(event.get("session_id") or "")).get("kind") or "")
    if kind:
        return kind == "interactive"
    flag = os.environ.get("CLAUDE_CODE_SESSION_ATTENDED")
    if flag in ("0", "1"):
        return flag == "1"
    if str(os.environ.get("CLAUDE_CODE_ENTRYPOINT") or "").startswith("sdk"):
        return False
    # Claude Code keeps a record of every tab a person has open (``sessions/<pid>.json``) and a file of the session
    # itself. A session with neither, on a machine where other tabs have a record, was started by a script
    # (``claude -p --no-session-persistence`` writes none, and a script may strip the environment that says so): found
    # 2026-12-21, two test calls synced as coding sessions. A session that keeps its own file is a tab someone can
    # come back to, whatever app opened it: it stays a person's.
    path = str(event.get("transcript_path") or "")
    if path and os.path.isfile(path):
        return True
    return not _claude_keeps_records()


def closing_reply(event: Dict[str, Any]) -> str:
    """What the agent said last in the turn that just ended: the Stop event's own ``last_assistant_message``, else
    the text at the end of the transcript, back to the last tool step or the person's message."""
    said = event.get("last_assistant_message")
    if isinstance(said, str) and said.strip():
        return said.strip()
    path = str(event.get("transcript_path") or "")
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - _TAIL_BYTES))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except Exception:
        return ""
    parts: List[str] = []
    codex = which(event) == CODEX
    for raw in reversed(lines):
        try:
            entry = json.loads(raw)
        except Exception:
            continue
        if not isinstance(entry, dict):
            continue
        if codex:
            p = entry.get("payload")
            if entry.get("type") != "response_item" or not isinstance(p, dict):
                continue
            if p.get("type") == "message" and p.get("role") == "assistant":
                parts.append("\n".join(b.get("text") or "" for b in p.get("content") or []
                                       if isinstance(b, dict) and b.get("type") == "output_text"))
            elif p.get("type") != "reasoning":
                break                                   # a tool step or the person's message: the reply began after it
            continue
        msg = entry.get("message")
        if not isinstance(msg, dict) or entry.get("isSidechain"):
            continue
        content = msg.get("content")
        if msg.get("role") != "assistant":
            break
        if isinstance(content, str):
            parts.append(content)
            continue
        blocks = [b for b in content or [] if isinstance(b, dict)]
        if any(b.get("type") == "tool_use" for b in blocks):
            break
        parts.append("\n".join(b.get("text") or "" for b in blocks if b.get("type") == "text"))
    return "\n".join(t for t in reversed(parts) if t.strip()).strip()


# ── Claude Code ──────────────────────────────────────────────────────────────

def _claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def claude_login() -> Tuple[str, str]:
    custom = os.environ.get("CLAUDE_CONFIG_DIR")
    path = Path(custom) / ".claude.json" if custom else Path.home() / ".claude.json"
    try:
        account = json.loads(path.read_text(encoding="utf-8")).get("oauthAccount") or {}
        return str(account.get("emailAddress") or ""), str(account.get("accountUuid") or "")
    except Exception:
        return "", ""


def _claude_live(session_id: str) -> Dict[str, Any]:
    """The live tab's own record (``sessions/<pid>.json``): its name, and whether a person started it."""
    try:
        for path in (_claude_dir() / "sessions").glob("*.json"):
            try:
                live = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if session_id and isinstance(live, dict) and live.get("sessionId") == session_id:
                return live
    except Exception:
        pass
    return {}


def _claude_keeps_records() -> bool:
    """Whether this Claude Code writes a live record per tab: at least one readable record with a session id."""
    try:
        for path in (_claude_dir() / "sessions").glob("*.json"):
            try:
                live = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if isinstance(live, dict) and live.get("sessionId"):
                return True
    except Exception:
        pass
    return False


def claude_session_name(session_id: str, transcript_path: str = "") -> str:
    name = _claude_live(session_id).get("name")
    return str(name) if name else _claude_title(transcript_path)


def _claude_title(transcript_path: str) -> str:
    """The title in the transcript: the name a person gave (``custom-title``) before the one made for them."""
    named = made = ""
    try:
        with open(transcript_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - _TAIL_BYTES))
            for raw in fh.read().decode("utf-8", "replace").splitlines():
                if "-title" not in raw:
                    continue
                try:
                    entry = json.loads(raw)
                except Exception:
                    continue
                if entry.get("type") == "custom-title":
                    named = str(entry.get("customTitle") or "")
                elif entry.get("type") == "ai-title":
                    made = str(entry.get("aiTitle") or "")
    except Exception:
        pass
    return named or made


# ── Codex ────────────────────────────────────────────────────────────────────

def _codex_dir() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def codex_login() -> Tuple[str, str]:
    """The email and the person's ChatGPT id, from the id token's claims. A key-only login or one kept in the
    system keychain has no such file: ``("", "")``."""
    try:
        token = (json.loads((_codex_dir() / "auth.json").read_text(encoding="utf-8")).get("tokens") or {}).get("id_token")
        body = str(token).split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        auth = claims.get("https://api.openai.com/auth") or {}
        return str(claims.get("email") or ""), str(auth.get("chatgpt_user_id") or auth.get("user_id") or claims.get("sub") or "")
    except Exception:
        return "", ""


def codex_session_name(session_id: str) -> str:
    """The thread's name; before it has one, its first message — what Codex itself shows."""
    if not session_id:
        return ""
    title = ""
    for path in _codex_databases():
        row = _thread_row(path, session_id)
        if row and row[0]:
            return row[0]
        title = title or (row[1] if row else "")
    return _indexed_name(session_id) or title


def _codex_databases() -> List[Path]:
    found = []
    for folder in (_codex_dir(), _codex_dir() / "sqlite"):
        try:
            found += [(p.stat().st_mtime, p) for p in folder.glob("state_*.sqlite")]
        except Exception:
            continue
    return [p for _, p in sorted(found, reverse=True)]


def _thread_row(path: Path, session_id: str) -> Tuple[str, str]:
    """``(name, title)`` of the thread, read-only. A database Codex is not holding open has no lock file to share,
    so the second try reads it as it lies on disk."""
    try:
        import sqlite3
    except Exception:
        return "", ""
    for mode in ("mode=ro", "immutable=1"):
        conn = None
        try:
            conn = sqlite3.connect(f"file:{path}?{mode}", uri=True, timeout=0.3)
            columns = {r[1] for r in conn.execute("PRAGMA table_info(threads)")}
            if "title" not in columns:
                return "", ""
            name = "name" if "name" in columns else "''"
            row = conn.execute(f"SELECT {name}, title FROM threads WHERE id = ?", (session_id,)).fetchone()
            return (str(row[0] or ""), str(row[1] or "")) if row else ("", "")
        except Exception:
            continue
        finally:
            if conn is not None:
                conn.close()
    return "", ""


def _indexed_name(session_id: str) -> str:
    """Older Codex versions keep the names in ``session_index.jsonl``, the newest line last."""
    name = ""
    try:
        for raw in (_codex_dir() / "session_index.jsonl").read_text(encoding="utf-8").splitlines():
            if session_id in raw:
                entry = json.loads(raw)
                if entry.get("id") == session_id:
                    name = str(entry.get("thread_name") or "") or name
    except Exception:
        pass
    return name


def rollout_turn(lines: List[str], start: int) -> Tuple[str, str, List[Dict[str, Any]]]:
    """``(thinking, reply text, token usage)`` written to a Codex transcript from line ``start`` on — the same
    three things ``hook_record._latest_turn_text`` takes from a Claude transcript.

    Codex repeats a usage line when nothing was spent (a rate-limit update), so a line counts only when the
    session's running total moved; the lines before ``start`` are walked for that total and the model."""
    thinking: List[str] = []
    said: List[str] = []
    usage: List[Dict[str, Any]] = []
    model, total = "", None
    for i, raw in enumerate(lines):
        fresh = i >= start
        if not fresh and '"token_count"' not in raw and '"turn_context"' not in raw:
            continue
        try:
            entry = json.loads(raw)
        except Exception:
            continue
        kind, p = entry.get("type"), entry.get("payload")
        if not isinstance(p, dict):
            continue
        if kind == "turn_context":
            model = str(p.get("model") or model)
        elif kind == "event_msg" and p.get("type") == "token_count":
            spent = p.get("info") or {}
            now = (spent.get("total_token_usage") or {}).get("total_tokens")
            if now is None or now == total:
                continue
            total = now
            last = spent.get("last_token_usage") or {}
            cached, wrote = int(last.get("cached_input_tokens") or 0), int(last.get("cache_write_input_tokens") or 0)
            if fresh:
                usage.append({
                    "turn": len(usage),
                    # Codex counts cached tokens inside the input; Claude's shape keeps them apart.
                    "input_tokens": max(0, int(last.get("input_tokens") or 0) - cached - wrote),
                    "output_tokens": int(last.get("output_tokens") or 0),
                    "cache_read_tokens": cached,
                    "cache_creation_tokens": wrote,
                    "model": model,
                })
        elif fresh and kind == "response_item" and p.get("type") == "message" and p.get("role") == "assistant":
            said += [b.get("text") or "" for b in p.get("content") or [] if isinstance(b, dict) and b.get("type") == "output_text"]
        elif fresh and kind == "response_item" and p.get("type") == "reasoning":
            thinking += [b.get("text") or "" for b in p.get("summary") or [] if isinstance(b, dict)]
    return "\n".join(t for t in thinking if t).strip(), "\n".join(t for t in said if t).strip(), usage
