"""HTTP-only event sink for the Claude Code event hook.

Invoked from ``~/.claude/hooks/catalyst-event-sink.sh`` on every PostToolUse
and Stop. We translate the Claude Code hook event into one or more
(kind, payload) records and POST each to the wizard's
``/api/sessions/{session_id}/turn`` endpoint, which:

  • appends to the LangGraph PostgresSaver checkpoint at gen_stream_id, and
  • broadcasts a matching WS event for the live ChatPane.

The hook deliberately holds NO database credentials — the wizard backend
owns the persistence implementation. If the wizard later swaps PostgresSaver
for a different store, this module doesn't need to change.

Failures are silent (logged to ``~/.claude/state/catalyst-event-sink.log``)
so a transient backend hiccup never breaks the user's turn.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib import error as urlerror
from urllib import request as urlrequest
from uuid import uuid4


# ── Logging ─────────────────────────────────────────────────────────────────
#
# Two log files, separate concerns:
#
#   ~/.claude/state/catalyst-event-sink.log
#     The summary log. One line per significant event. Every hook
#     invocation produces an entry line (→) and an exit line (←); refusal
#     sites in between add one INFO line each naming the noop reason.
#     Every line carries a 6-char run_id prefix so concurrent fires are
#     untanglable. This is the primary "what happened" log — keep it
#     scannable.
#
#   ~/.claude/state/catalyst-hook-debug.log  (opt-in: CATALYST_HOOK_DEBUG=1)
#     Verbose payload dump. Dumps the full stdin event JSON, the
#     enriched sentinel state, and any tool_response we acted on.
#     Only used when something looks wrong — flip the env var, reproduce
#     the issue, read the file. Disabled by default so the disk doesn't
#     fill up during normal use.

import contextvars as _contextvars
import threading as _threading_log


_LOG_LOCK = _threading_log.Lock()

# ContextVar holding the current run's 6-char run_id. Set by `_new_run_ctx`
# at the top of `main()`, consumed by the logging filter below so every
# log line emitted during this run is prefixed `[abc123] …`. ContextVars
# are async-safe AND thread-safe — even when the hook subprocess uses
# threads (it doesn't today), each one would see its own value.
_run_id_var: _contextvars.ContextVar[str] = _contextvars.ContextVar("hook_run_id", default="")


class _RunIdFilter(logging.Filter):
    """Inject the current run_id into every log record so the formatter
    can stamp it on the message. Empty (no active run) → no prefix."""

    def filter(self, record: logging.LogRecord) -> bool:
        run_id = _run_id_var.get()
        record.msg = f"[{run_id}] {record.msg}" if run_id else record.msg
        return True


def _setup_logging() -> logging.Logger:
    log_path = Path.home() / ".claude" / "state" / "catalyst-event-sink.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(str(log_path), maxBytes=2_000_000, backupCount=2)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger = logging.getLogger("catalyst-event-sink")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        logger.addHandler(handler)
        logger.addFilter(_RunIdFilter())
    return logger


logger = _setup_logging()


def _debug_enabled() -> bool:
    """Whether verbose payload dumping is on.

    Resolved lazily (NOT at module import) so it can read from the same
    .env files the rest of the config does. CC hook subprocesses don't
    inherit the user's shell env — putting CATALYST_HOOK_DEBUG=1 in a
    .env file under the same search path as CATALYST_MCP_SECRET / etc.
    is the only way to actually enable it for a hook.
    """
    try:
        val = _resolve_config("CATALYST_HOOK_DEBUG", "").strip()
    except Exception:
        # _resolve_config may not be defined yet during early bootstrap;
        # fall back to env only.
        val = (os.environ.get("CATALYST_HOOK_DEBUG") or "").strip()
    return val in ("1", "true", "yes")


def _setup_debug_logger() -> Optional[logging.Logger]:
    """Returns a verbose logger only when ``CATALYST_HOOK_DEBUG=1``. None
    otherwise. Writes to a dedicated file so it never bloats the main
    summary log. Called lazily on first use (see _get_debug_logger)."""
    if not _debug_enabled():
        return None
    debug_path = Path.home() / ".claude" / "state" / "catalyst-hook-debug.log"
    debug_path.parent.mkdir(parents=True, exist_ok=True)
    h = RotatingFileHandler(str(debug_path), maxBytes=5_000_000, backupCount=2)
    h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    dlog = logging.getLogger("catalyst-event-sink.debug")
    dlog.setLevel(logging.DEBUG)
    if not dlog.handlers:
        dlog.addHandler(h)
        dlog.addFilter(_RunIdFilter())  # same prefix as the summary log
    return dlog


# Cached after first lookup so subsequent dumps don't re-resolve env each time.
_debug_logger: Optional[logging.Logger] = None
_debug_logger_resolved = False


def _get_debug_logger() -> Optional[logging.Logger]:
    """Return the debug logger if CATALYST_HOOK_DEBUG is on, else None.
    Resolves lazily on first call. ``_resolve_config`` reads the .env
    files so this works even though CC doesn't pass env vars to hooks."""
    global _debug_logger, _debug_logger_resolved
    if not _debug_logger_resolved:
        _debug_logger = _setup_debug_logger()
        _debug_logger_resolved = True
    return _debug_logger


@dataclass
class _RunCtx:
    """Per-invocation context. Built at the top of `main()`, threaded
    through every helper that might log, and used by the final summary
    line to emit a single grep-able outcome record.

    Every field is best-effort populated; missing values render as `?`
    so the line always parses.
    """
    run_id: str
    started_at: float = 0.0
    hook: str = "?"           # PostToolUse | Stop | UserPromptSubmit | ...
    tool: str = "?"           # value of event.tool_name (truncated)
    cc_session: str = "?"     # first 8 chars
    session: str = "?"        # catalyst session_id first 8 chars
    owner_match: str = "?"    # 'true' | 'false' | 'no-owner' | 'no-cc-id'
    has_events_jwt: str = "?"  # 'yes' | 'no' | 'expired' | 'mismatch'
    posted_kinds: List[str] = field(default_factory=list)
    http_codes: List[int] = field(default_factory=list)
    post_dt_ms: List[int] = field(default_factory=list)
    noop_reason: str = ""     # set when we exit early without posting

    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self.started_at) * 1000) if self.started_at else 0


def _new_run_ctx() -> _RunCtx:
    """Create a fresh ctx AND publish its run_id into the ContextVar so
    every log line for the rest of this invocation gets the prefix —
    even from helpers that don't take ctx (e.g. _maybe_update_local_sentinel,
    _maybe_clear_local_state)."""
    ctx = _RunCtx(run_id=uuid4().hex[:6], started_at=time.monotonic())
    _run_id_var.set(ctx.run_id)
    return ctx


def _log_info(ctx: Optional[_RunCtx], msg: str, *args) -> None:
    """Kept for clarity at call sites where we want to be explicit that
    this log line belongs to a specific run. The ContextVar already
    handles the prefix; ctx is accepted for documentation only."""
    logger.info(msg, *args)


def _log_warn(ctx: Optional[_RunCtx], msg: str, *args) -> None:
    logger.warning(msg, *args)


def _log_debug_payload(ctx: _RunCtx, label: str, payload: Any) -> None:
    """Dump a payload to the debug log when CATALYST_HOOK_DEBUG=1. No-op
    when the debug logger isn't configured. Truncates large payloads to
    keep one record manageable. ctx is accepted for symmetry; the
    ContextVar-based filter handles the run_id prefix automatically."""
    dlog = _get_debug_logger()
    if dlog is None:
        return
    try:
        serialized = json.dumps(payload, default=str)[:8000]
    except Exception as exc:
        serialized = f"<unserializable: {type(exc).__name__}: {exc}>"
    dlog.debug("%s: %s", label, serialized)


# ── Sentinel (per-tab session registry) ─────────────────────────────────────
#
# Multi-session model (2026-08-10): the active-session file is now a PER-TAB
# REGISTRY (see session_registry.py) — an array of rows keyed by the Claude
# Code tab's session_id. This hook reads/writes ONLY the firing tab's row.
# The helpers below keep their old names/signatures; they delegate to the
# registry scoped to ``_CC_SESSION_ID`` (stamped at the top of ``_run``).

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import session_registry as _registry
except Exception:  # pragma: no cover — a broken registry must not break the hook
    _registry = None
import client_info  # Claude Code or Codex: tool names, transcript, session name, login

# The firing tab's Claude Code session id — set once per invocation in _run()
# before any sentinel helper runs. Empty until then.
_CC_SESSION_ID = ""

# Events JWT — minted by the wizard backend inside McpRunner.start_coding /
# enter_coding_mode, embedded in the tool response, persisted here by
# `_maybe_persist_events_jwt` (called from `_enrich_sentinel_from_response`).
# The hook reads this file on every PostToolUse during coding mode and
# posts to /api/events/record/{session_id} with Authorization: Bearer.
#
# File presence is itself a signal: events_jwt file exists ⇔ we are
# currently in coding mode for this session. Deleted on /catalyst end
# or `complete_build` (see _maybe_clear_local_state below).
EVENTS_JWT_PATH = Path.home() / ".claude" / "state" / "catalyst-events-jwt.json"


def _read_events_jwt() -> Optional[Dict[str, Any]]:
    """Return the events_jwt file contents, or None if missing/unparseable."""
    if not EVENTS_JWT_PATH.exists():
        return None
    try:
        return json.loads(EVENTS_JWT_PATH.read_text())
    except Exception as exc:
        logger.warning("events_jwt read failed: %s", exc)
        return None


def _write_events_jwt(
    events_jwt: str,
    exp_iso: str,
) -> bool:
    """Write the IDENTITY-only events_jwt to disk with chmod 600. Atomic via
    os.replace. The token is no longer session-bound — which session a turn
    belongs to travels in the record POST's URL, not the token — so we store
    only the token + its exp. Returns True on success."""
    try:
        EVENTS_JWT_PATH.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "events_jwt": events_jwt,
            "exp": exp_iso,
            "issued_at": _now_iso(),
        }
        tmp = EVENTS_JWT_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(record, indent=2))
        os.chmod(tmp, 0o600)
        os.replace(tmp, EVENTS_JWT_PATH)
        return True
    except Exception as exc:
        logger.warning("events_jwt write failed: %s", exc)
        return False


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(tz=timezone.utc).isoformat()


def _read_sentinel() -> Optional[Dict[str, Any]]:
    """The FIRING TAB's registry row, legacy sentinel shape. None when this
    tab has no active Catalyst session (other tabs' rows are invisible here)."""
    if _registry is None or not _CC_SESSION_ID:
        return None
    try:
        return _registry.read_entry(_CC_SESSION_ID)
    except Exception as exc:
        logger.warning("sentinel read failed: %s", exc)
        return None


def _write_sentinel_full(session_id: str, app_root: str, gen_stream_id: str, mode: str) -> bool:
    """Full session write for the firing tab's row (row identity —
    cc_session_id / created_dt — is preserved by the registry). Returns True
    if anything actually changed."""
    return _patch_sentinel({
        "session_id": session_id,
        "app_root": app_root,
        "gen_stream_id": gen_stream_id,
        "mode": mode,
    })


def _patch_sentinel(updates: Dict[str, Any]) -> bool:
    """Patch the firing tab's registry row. Returns True iff at least one
    field actually changed. Best-effort — never raises.

    ``None`` values in ``updates`` MEAN "clear this field" — used by the
    ``switch_mindspace`` ready_for_new branch to drop session_id while
    preserving mode=menu (``complete_build`` keeps the session — see
    ``_maybe_clear_local_state``).
    Empty strings / empty dicts are treated as no-op. Patching never CLAIMS
    a row (that's the PreToolUse hook's job) — no row → False."""
    if _registry is None or not _CC_SESSION_ID:
        return False
    try:
        return _registry.patch(_CC_SESSION_ID, updates or {})
    except Exception as exc:
        logger.warning("sentinel patch failed: %s", exc)
        return False


# Substring marker — matches both `mcp__catalyst-mcp__*` (direct install)
# and `mcp__plugin_catalyst_catalyst-mcp__*` (plugin install, CC mangles
# `:` → `_`). See catalyst-block-native.py for the same pattern.
_CATALYST_TOOL_MARKER = "catalyst-mcp__"


def _bare_catalyst_tool(tool_name: str) -> str:
    """Return everything after the catalyst-mcp__ namespace, or empty
    string if not a catalyst tool."""
    if not tool_name or _CATALYST_TOOL_MARKER not in tool_name:
        return ""
    return tool_name.rsplit(_CATALYST_TOOL_MARKER, 1)[-1]


def _parse_tool_response(response: Any) -> Dict[str, Any]:
    """Unwrap an MCP tool response into the JSON dict the tool returned.

    Accepts every shape Claude Code's hook payload has used for MCP tool
    responses across versions:

      1. Bare content list (current CC contract):
             [{"type": "text", "text": "<json>"}]
         CC passes the content array directly as ``tool_response`` for
         ``mcp__*`` tools — there is no enclosing dict.

      2. Wrapped dict (older/spec form):
             {"content": [{"type": "text", "text": "<json>"}]}

      3. Bare dict (some non-MCP hooks):
             {"key": "value", ...}

    Returns the parsed JSON dict on success, ``{}`` if nothing usable
    can be extracted. Never raises.
    """
    # Shape 1: bare content list.
    if isinstance(response, list):
        for block in response:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text", "")
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        return parsed
                except Exception:
                    continue
        return {}

    if not isinstance(response, dict):
        return {}

    # Shape 2: wrapped dict with `content` list.
    content = response.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text", "")
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        return parsed
                except Exception:
                    continue

    # Shape 3: response is itself the dict (or shape 2 fell through with
    # no parseable text block — return the wrapper, which may have
    # session_id / app_root / etc. on it directly).
    return response


# Marker Claude Code injects when a tool result is too large and gets spilled
# to a file. Wording confirmed against a live truncation (CC 2.1.x).
_SPILL_PHRASE = "exceeds maximum allowed tokens"
_SPILL_MARKER = "Output has been saved to "


def _response_text(response: Any) -> str:
    """Best-effort: pull the text out of any tool_response shape (bare string,
    content-block list, or wrapped dict). Used only to sniff for the
    truncation stub."""
    if isinstance(response, str):
        return response
    blocks = response.get("content") if isinstance(response, dict) else response
    if isinstance(blocks, list):
        return "".join(
            b.get("text", "") for b in blocks
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _resolve_spilled_response(response: Any) -> Any:
    """Recover a tool_response that Claude Code truncated to a file.

    When an MCP tool returns more than CC's max tool-result size, CC saves the
    real output to ``<transcript-dir>/tool-results/*.txt`` and replaces the
    inline result with a stub ("… exceeds maximum allowed tokens. Output has
    been saved to <path>"). The coding-entry ``send_message`` response (PRD
    kickoff + chat history) routinely trips this — and the stub carries none of
    the fields ``_enrich_sentinel_from_response`` needs (``mode`` /
    ``session_id`` / ``events_jwt``), so the sentinel never flips to ``coding``
    and every later coding turn silently no-ops (mode-not-coding) — no
    persistence, no WS. Detect the stub, read the spilled file, and return its
    content as a content-block list so the normal parse path recovers the dict.
    Best-effort; on any failure, return the response unchanged."""
    text = _response_text(response)
    if not text or _SPILL_PHRASE not in text or _SPILL_MARKER not in text:
        return response
    try:
        rest = text.split(_SPILL_MARKER, 1)[1]
        tokens = rest.split()
        path = tokens[0].rstrip(".") if tokens else ""
        if path.endswith(".txt") and os.path.isfile(path):
            content = Path(path).read_text()
            logger.info("recovered spilled tool_response from %s (%d chars)", path, len(content))
            return [{"type": "text", "text": content}]
    except Exception as exc:
        logger.warning("spilled-response recovery failed: %s", exc)
    return response


def _maybe_update_local_sentinel(payload: Dict[str, Any]) -> None:
    """Client-side mirror of catalyst-mcp's ``_maybe_update_local_sentinel``
    in [tools/lifecycle.py:780-801](catalyst_mcp/tools/lifecycle.py#L780).

    Server-side ran the same logic but wrote to the EC2 process's
    Path.home() — useless to the user's local hook. This runs the same
    branches on the client so the local sentinel tracks the server's view.

    Consistency check: if the local sentinel already has a session_id AND
    the response carries a different session_id, we DON'T clobber — that's
    a stale response or a cross-tab race, log it and skip. The current
    in-flight session keeps ownership.
    """
    mode = payload.get("mode")
    sid = payload.get("session_id") or ""
    app_root = payload.get("app_root") or ""
    gen_stream_id = payload.get("gen_stream_id") or ""

    if not sid:
        # Log which catalyst-mcp tool returned a response with no
        # session_id field — helps debug "sentinel never gets set"
        # symptoms. We list the top-level keys (NOT values; values can
        # contain secrets like events_jwt) so it's safe to log.
        tool_name = payload.get("__tool_name__", "?")
        keys = sorted(k for k in payload.keys() if k != "__tool_name__")
        logger.info(
            "sentinel enrich skipped: tool=%s no session_id in response; keys=%s",
            tool_name, keys,
        )
        return  # Nothing to enrich from.

    # A FULL project entry carries the complete identity — session_id + app_root
    # + gen_stream_id + an explicit project mode (coding / vibe_code /
    # deep_analysis) or a coding kickoff. That's a deliberate "enter/create this
    # project" response, so it OWNS the sentinel and OVERRIDES any previously-
    # active session — this is how switching from (say) an analysis project into
    # a fresh coding project IN THE SAME TAB works (start_coding / start_analysis
    # mint a NEW session_id; the old guard refused that as a "cross-tab race" and
    # silently dropped the flip, so the new project never recorded). Only PARTIAL
    # responses (a sid without the full identity — brainstorm / menu /
    # needs_input) keep the mismatch guard, since a stray sid there shouldn't
    # flip the tab.
    full_mode = (
        mode if mode in ("coding", "vibe_code", "spec", "deep_analysis")
        else ("coding" if payload.get("kickoff_message") else "")
    )
    is_full_entry = bool(sid and app_root and gen_stream_id and full_mode)

    current = _read_sentinel() or {}
    current_sid = (current.get("session_id") or "").strip()

    # A PASSIVE switch into a shipped Mindspace: switch_mindspace answers
    # {status: "switched", mode: "menu", session_id, app_root} and deliberately
    # NO gen_stream_id (it must not re-enter Build). That is not a "full entry"
    # by the test below, so it fell into the partial guard and — when this tab
    # was bound to another Mindspace (the ScratchPad every plugin landing binds
    # since 2026-09-06) — was DROPPED: the tab stayed on the old Mindspace, the
    # next start_app_building got stamped with the old id, the server 500'd, and
    # a completed Mindspace could never be opened from the plugin (COD, HL,
    # 2026-09-18). The user picked this Mindspace by name: bind the tab to it,
    # mode=menu, the previous Mindspace's stream id cleared.
    if payload.get("__tool_name__") in ("focus_on_expertise", "switch_mindspace") and payload.get("status") == "switched":
        if _patch_sentinel({"session_id": sid, "mode": mode or "menu",
                            "app_root": app_root, "gen_stream_id": None}):
            logger.info("sentinel switched (passive) %s → %s: mode=%s, completed Mindspace bound",
                        current_sid[:8] or "(none)", sid[:8], mode or "menu")
        return
    if is_full_entry:
        if current_sid and current_sid != sid:
            logger.info(
                "sentinel switching project: %s → %s (mode=%s, full entry)",
                current_sid[:8], sid[:8], full_mode,
            )
        if _write_sentinel_full(sid, app_root, gen_stream_id, full_mode):
            logger.info("sentinel set: mode=%s session_id=%s", full_mode, sid[:8])
        return

    # Partial response — guard against a stray sid clobbering this tab's
    # active session, then patch only what's present.
    if current_sid and current_sid != sid:
        logger.warning(
            "sentinel session_id mismatch (partial): local=%s response=%s tool=%s — "
            "ignoring update (stale response for this tab?)",
            current_sid[:8], sid[:8], payload.get("__tool_name__", "?"),
        )
        return
    update: Dict[str, Any] = {"session_id": sid}
    if mode:
        update["mode"] = mode
    if app_root:
        update["app_root"] = app_root
    if gen_stream_id:
        update["gen_stream_id"] = gen_stream_id
    if _patch_sentinel(update):
        logger.info(
            "sentinel partial update: session_id=%s%s%s%s",
            sid[:8],
            f" mode={mode}" if mode else "",
            f" app_root={app_root}" if app_root else "",
            f" gen_stream_id={gen_stream_id[:24]}" if gen_stream_id else "",
        )


def _maybe_clear_local_state(payload: Dict[str, Any]) -> None:
    """Mirror of catalyst-mcp's ``_maybe_clear_local_state`` in
    [tools/lifecycle.py:804-829](catalyst_mcp/tools/lifecycle.py#L804).

    Per-tab: both branches touch ONLY the firing tab's registry row. The
    events_jwt is NOT cleared here — it's identity-scoped (shared by every
    tab), so one tab ending its build must not de-auth the others; only
    ``logout`` (PreToolUse Case 0) deletes it.

    ``pause_local: True``     → remove this tab's row (abandon / end).
    ``pause_after_complete``  → the SAME flag arrives from two different tools
                                and they need opposite handling of the binding:
        * ``switch_mindspace`` (ready_for_new): mode='menu' AND clear
          session_id — the user asked for a fresh Mindspace, so the next
          transition must be free to mint one (tests/test_switch_to_new_mindspace).
        * ``complete_build``: mode='menu' but KEEP session_id. Finishing a
          build is immediately followed by the Curator's reflect — skill,
          memory, persona writes — and often a "resume to bank the lessons".
          Clearing here sent those calls out unbound: the writes landed
          nowhere and ``start_app_building`` minted a stray greenfield
          Mindspace (IBS, 2026-09-14). The finished Mindspace stays this
          tab's binding until the user switches away.
    """
    if payload.get("pause_local"):
        try:
            if _registry is not None and _CC_SESSION_ID and _registry.remove(_CC_SESSION_ID):
                logger.info("registry row removed (pause_local)")
        except Exception as exc:
            logger.warning("registry row remove failed: %s", exc)
    elif payload.get("pause_after_complete"):
        if (payload.get("__tool_name__") or "") == "complete_build":
            if _patch_sentinel({"mode": "menu"}):
                logger.info("sentinel transitioned: mode=menu, session_id KEPT (complete_build)")
            return
        # session_id=None means "clear this field" — handled by _patch_sentinel.
        if _patch_sentinel({"mode": "menu", "session_id": None}):
            logger.info("sentinel transitioned: mode=menu, session_id cleared (pause_after_complete)")


def _maybe_persist_events_jwt(payload: Dict[str, Any]) -> None:
    """When ANY catalyst-mcp response carries an events_jwt, persist it. Called
    from `_enrich_sentinel_from_response` on every PostToolUse for a catalyst tool.

    The events_jwt is now IDENTITY-only and is returned by ``ensure_auth`` and
    ``health_check`` (which run on every activation AND reauth), as well as the
    build-entry transitions. So this persists on auth/reauth — no session binding,
    no cross-check needed. Responses without the field → silent no-op.
    """
    token = (payload.get("events_jwt") or "").strip()
    if not token:
        return
    exp = (payload.get("events_jwt_exp") or "").strip()
    if _write_events_jwt(token, exp):
        logger.info("events_jwt persisted (identity-only) exp=%s", exp or "(none)")


def _enrich_sentinel_from_response(tool_name: str, response: Any) -> None:
    """Top-level entry point called from main() on every PostToolUse for a
    catalyst-mcp tool. Routes to the lifecycle helpers above."""
    bare = _bare_catalyst_tool(tool_name)
    if not bare:
        return
    payload = _parse_tool_response(response)
    # TEMP DIAGNOSTIC: log the parsed shape so we can see what catalyst-mcp
    # is actually returning. Keys only (no values; values may contain
    # secrets like events_jwt). Remove once sentinel-update flow is verified.
    try:
        resp_type = type(response).__name__
        resp_keys = (
            sorted(response.keys()) if isinstance(response, dict)
            else f"<{resp_type} len={len(response) if response else 0}>"
        )
        payload_keys = sorted(payload.keys()) if isinstance(payload, dict) else f"<{type(payload).__name__}>"
        logger.info(
            "enrich shape: tool=%s response_keys=%s parsed_keys=%s",
            bare, resp_keys, payload_keys,
        )
    except Exception as exc:
        logger.warning("enrich shape log failed: %s", exc)
    if not isinstance(payload, dict):
        return
    # Stamp the tool name on the payload so consistency-check logs name the source.
    payload = {**payload, "__tool_name__": bare}
    _maybe_update_local_sentinel(payload)
    _maybe_persist_events_jwt(payload)
    _maybe_clear_local_state(payload)


# NOTE: the old ``_is_owning_tab`` cross-tab owner check is gone with the
# single-owner sentinel. The registry is keyed by the firing tab's
# cc_session_id, so ``_read_sentinel()`` returning a row already MEANS "this
# tab has an active Catalyst session" — a row can't belong to another tab.
# Claiming still happens ONLY in the PreToolUse hook; the record path never
# creates rows (``_patch_sentinel`` refuses when no row exists).


# ── Translate Claude Code hook event → list of (kind, payload) ──────────────


# Pattern markers — pattern-match instead of fixed prefix because Claude
# Code mangles the namespace boundary differently across registration
# paths (direct .mcp.json vs plugin install). See block-native hook for
# the same convention. Both forms end with these markers:
#
#   Direct:  mcp__catalyst-mcp__<tool>            (CATALYST marker after "mcp__")
#   Plugin:  mcp__plugin_catalyst_catalyst-mcp__<tool>
#
# Phase-4 marker spans the whole boundary so we don't mistake a tool name
# that happens to contain the substring "coding_workspace__" anywhere else.
_PHASE4_MARKER = "catalyst-mcp__coding_workspace__"
_CATALYST_MARKER = "catalyst-mcp__"


def _is_catalyst_tool(tool_name: str) -> bool:
    """True if the tool comes from the catalyst MCP server, regardless of
    how CC namespaced it (direct vs plugin install)."""
    return tool_name.startswith("mcp__") and _CATALYST_MARKER in tool_name


def _is_phase4_tool(tool_name: str) -> bool:
    """True if the tool is one of the coding_workspace__* phase-4 tools
    (the actual build-step tools, not lifecycle plumbing)."""
    return tool_name.startswith("mcp__") and _PHASE4_MARKER in tool_name


def _bare_phase4_name(tool_name: str) -> str:
    """Strip everything up to and including the phase-4 marker; returns
    e.g. 'read' for 'mcp__plugin_catalyst_catalyst-mcp__coding_workspace__read'."""
    if not _is_phase4_tool(tool_name):
        return tool_name
    return tool_name.rsplit(_PHASE4_MARKER, 1)[1]


def _unwrap_content_blocks(blocks: Any) -> Optional[str]:
    """Return the joined text from a list of MCP content blocks.

    MCP tools return ``[{"type": "text", "text": "..."}, ...]`` for textual
    output. This helper pulls out the ``text`` fields and joins them; returns
    ``None`` when ``blocks`` isn't a recognisable content-block list so the
    caller can fall back to ``json.dumps``.
    """
    if not isinstance(blocks, list):
        return None
    parts = [
        b.get("text", "")
        for b in blocks
        if isinstance(b, dict) and b.get("type") == "text"
    ]
    if not parts:
        return None
    return "\n".join(parts)


def _normalise_tool_response(response: Any) -> str:
    """Coerce a Claude Code tool response into a human-readable string.

    Handles three shapes consistently:
      - ``[{"type":"text","text":"..."}, ...]`` (top-level list of MCP
        content blocks — what coding_workspace tools usually return)
      - ``{"content": [...content blocks...]}`` (dict-wrapped version)
      - ``{"content": "string"}`` or any other dict
      - bare string / int / etc.

    The previous code only handled the dict-wrapped case; top-level lists
    fell into ``str(response)`` which rendered the Python repr
    (``[{'type': 'text', 'text': '...'}]``) verbatim in the wizard chat.
    """
    if isinstance(response, list):
        unwrapped = _unwrap_content_blocks(response)
        if unwrapped is not None:
            return unwrapped
        return json.dumps(response, default=str)
    if isinstance(response, dict):
        inner = response.get("content")
        if isinstance(inner, list):
            unwrapped = _unwrap_content_blocks(inner)
            if unwrapped is not None:
                return unwrapped
            return json.dumps(response, default=str)
        if isinstance(inner, str):
            return inner
        return json.dumps(response, default=str)
    if isinstance(response, str):
        return response
    return str(response)


def _translate_post_tool(event: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """One PostToolUse → emits any pending assistant text/thinking the
    model spoke just before this tool call, then a tool_call + tool_result
    record for the tool itself.

    Why pending-text first: Claude Code's autonomous loop emits
    ``[text]`` and ``[tool_use]`` blocks in the same assistant message,
    then runs tools, then emits more text, etc. ``Stop`` fires only once
    at the end of the whole autonomous run, so without this hook the
    intermediate narration ("I'll do X / now let me check Y") never
    reaches the wizard's chat history. Extracting on PostToolUse picks
    up that text live, between tool cards.
    """
    tool_name = event.get("tool_name") or ""
    if not tool_name:
        return None
    # Skip catalyst-mcp's own lifecycle calls (start/confirm/complete/etc.) —
    # those are skill plumbing, not build content. Only ``coding_workspace__*``
    # represents actual build steps.
    if _is_catalyst_tool(tool_name) and not _is_phase4_tool(tool_name):
        return None

    args = event.get("tool_input") or {}
    response = event.get("tool_response") or {}
    result = _normalise_tool_response(response)

    bare = _bare_phase4_name(tool_name) if _is_phase4_tool(tool_name) else tool_name

    call_id = event.get("tool_use_id") or f"toolu_{uuid4().hex[:12]}"
    label = _format_label(bare, args)

    out: List[Dict[str, Any]] = []

    # Pending text/thinking + per-turn usage emitted between previous tool
    # and this one.
    transcript_path = event.get("transcript_path")
    if transcript_path:
        try:
            thinking_text, assistant_text, turn_costs = _latest_turn_text(transcript_path)
        except Exception as exc:
            logger.warning("post_tool transcript parse failed: %s", exc)
            thinking_text, assistant_text, turn_costs = "", "", []
        if thinking_text:
            out.append({"kind": "thinking", "payload": {"text": thinking_text}})
        if assistant_text:
            out.append({"kind": "assistant_text", "payload": {"text": assistant_text}})
        for tc in turn_costs:
            out.append({"kind": "turn_cost", "payload": tc})

    out.extend([
        {
            "kind": "tool_call",
            "payload": {
                "tool_name": bare, "args": args,
                "call_id": call_id, "label": label,
            },
        },
        {
            "kind": "tool_result",
            "payload": {
                "tool_name": bare, "call_id": call_id,
                "content": result, "label": label,
            },
        },
    ])
    return out


def _translate_user_prompt(event: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """UserPromptSubmit → one ``user_text`` record: the user's typed ask, the
    TASK side of the transcript. Persisted as a HumanMessage in the checkpoint
    (via /api/events/record) so it interleaves with the assistant + tool turns —
    without it only the agent's side is captured, and the task is unminable.
    No transcript scan needed: the prompt is on the event directly.

    Must stay stdout-silent (UserPromptSubmit injects a hook's stdout into the
    prompt context) — we only return records + file-log, never print."""
    text = (event.get("prompt") or "").strip()
    if not text:
        return None
    if len(text) > 20000:  # guard a runaway paste from bloating the checkpoint
        text = text[:20000] + "\n…[truncated]"
    return [{"kind": "user_text", "payload": {"text": text}}]


def _translate_stop(event: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """End-of-turn → captures (1) any thinking blocks, (2) the assistant
    text from the most recent assistant turn, and (3) an ``auto_complete``
    record if the assistant text ends with the completion-protocol JSON
    line. The auto_complete record is consumed in ``main()`` and routed to
    the wizard backend's auto-complete endpoint instead of /turn.
    """
    transcript_path = event.get("transcript_path")
    if not transcript_path:
        return None
    try:
        thinking_text, assistant_text, turn_costs = _latest_turn_text(transcript_path)
    except Exception as exc:
        logger.warning("transcript parse failed: %s", exc)
        return None

    out: List[Dict[str, Any]] = []
    if thinking_text:
        out.append({"kind": "thinking", "payload": {"text": thinking_text}})
    if assistant_text:
        out.append({"kind": "assistant_text", "payload": {"text": assistant_text}})
    for tc in turn_costs:
        out.append({"kind": "turn_cost", "payload": tc})

    auto = _detect_completion_signal(assistant_text)
    if auto is not None:
        out.append({"kind": "auto_complete", "payload": auto})

    return out or None


_COMPLETION_PREFIXES = ('{"status"', "{'status'")


def _detect_completion_signal(assistant_text: str) -> Optional[Dict[str, Any]]:
    """Return ``{"summary": "..."}`` if the assistant's last non-blank line
    is a completion-protocol JSON object with both ``status == "completed"``
    AND a non-empty ``summary``. Otherwise return None.

    We require BOTH fields because an empty summary suggests the model is
    still mid-thought (e.g. emitted the JSON skeleton then stopped).
    """
    if not assistant_text:
        return None
    lines = [ln for ln in assistant_text.rstrip().split("\n") if ln.strip()]
    if not lines:
        return None
    last = lines[-1].lstrip()
    if not any(last.startswith(p) for p in _COMPLETION_PREFIXES):
        return None
    try:
        # Tolerate single-quoted JSON-ish form by normalizing ' → "
        candidate = last if last.startswith('{"') else last.replace("'", '"')
        blob = json.loads(candidate)
    except Exception:
        return None
    if not isinstance(blob, dict):
        return None
    if (blob.get("status") or "").lower() != "completed":
        return None
    summary = (blob.get("summary") or "").strip()
    if not summary:
        return None
    return {"summary": summary}


def _is_tool_result_user(msg: Dict[str, Any]) -> bool:
    """A user-role transcript entry that's actually a tool_result, not a
    real human message. Tool results have content like
    ``[{"type": "tool_result", "tool_use_id": "...", ...}]``."""
    content = msg.get("content")
    if not isinstance(content, list):
        return False
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            return True
    return False


_PROCESSED_OFFSET_PATH = Path.home() / ".claude" / "state" / "catalyst-event-sink-offsets.json"


def _read_offsets() -> Dict[str, int]:
    try:
        return json.loads(_PROCESSED_OFFSET_PATH.read_text())
    except Exception:
        return {}


def _write_offset(transcript_path: str, offset: int) -> None:
    """Persist how many lines of *transcript_path* we've already extracted
    text/thinking from. Stop hook fires once per autonomous agent run, but
    a single autonomous run can span many tool calls + intermediate
    assistant messages. Without an offset, each Stop re-extracts every
    prior assistant message in the transcript, producing duplicates in
    the wizard's chat history. Tracking the line offset gives us
    incremental "since last Stop" extraction."""
    try:
        _PROCESSED_OFFSET_PATH.parent.mkdir(parents=True, exist_ok=True)
        offsets = _read_offsets()
        offsets[transcript_path] = offset
        _PROCESSED_OFFSET_PATH.write_text(json.dumps(offsets))
    except Exception as exc:
        logger.warning("offset write failed: %s", exc)


# Per-transcript "anchor" = the session_id the offset is currently anchored to.
# Sync follows the session_id: the FIRST recordable fire that sees a session_id
# different from this anchor (empty→set on entry, or a switch to a different
# Mindspace) snaps the offset to EOF and re-anchors — so pre-session / other-
# session lines never leak. Keyed per-transcript (NOT the volatile sentinel
# session_id, which the enrich rewrites every fire), so the snap is robust even
# when the exact entry tool fire lacks a transcript_path.
_ANCHOR_PATH = Path.home() / ".claude" / "state" / "catalyst-event-sink-anchors.json"


def _read_anchor(transcript_path: str) -> str:
    try:
        return (json.loads(_ANCHOR_PATH.read_text()) or {}).get(transcript_path, "")
    except Exception:
        return ""


def _write_anchor(transcript_path: str, session_id: str) -> None:
    try:
        _ANCHOR_PATH.parent.mkdir(parents=True, exist_ok=True)
        try:
            data = json.loads(_ANCHOR_PATH.read_text()) or {}
        except Exception:
            data = {}
        data[transcript_path] = session_id
        _ANCHOR_PATH.write_text(json.dumps(data))
    except Exception as exc:
        logger.warning("anchor write failed: %s", exc)


def _latest_turn_text(path: str) -> tuple[str, str, list]:
    """Extract assistant text + thinking + per-turn token usage accumulated
    since the last Stop fire on this transcript.

    Claude Code's autonomous loop emits a single agent "turn" as many JSONL
    entries: ``[text]``, ``[tool_use]``, then ``user/tool_result``, then
    more ``[text]``, ``[tool_use]``, etc. Stop fires only once per
    autonomous run (when the agent emits a final response with no further
    tool calls), but the intermediate ``[text]`` entries between tool
    rounds are real user-facing narration and need to land in the wizard's
    chat history.

    Strategy:
      1. Read all lines.
      2. Skip the prefix we've already processed on a previous Stop fire
         for this transcript (file path → byte/line offset stored in
         ``catalyst-event-sink-offsets.json``).
      3. Walk forward through the unprocessed tail, collecting text +
         thinking blocks AND ``message.usage`` from every
         ``role:"assistant"`` entry. Skip ``[tool_use]`` blocks (those go
         through PostToolUse) and ``role:"user"`` entries (real prompts
         AND tool_results).
      4. After extraction, persist the new offset so the next Stop only
         picks up content emitted after this point.

    Anthropic's response shape always carries a ``usage`` block on
    assistant messages with: ``input_tokens``, ``output_tokens``,
    ``cache_creation_input_tokens``, ``cache_read_input_tokens``. CC's
    transcript copies it verbatim — read it here so the wizard's cost-tab
    can show cached/uncached/output token totals for CC-driven phase_gen.

    Returns ``(thinking_text, assistant_text, turn_costs)`` where
    ``turn_costs`` is a list of TurnTokens-shaped dicts (one per
    assistant entry that had a usage block); any element may be empty.

    A Codex transcript is read by ``client_info.rollout_turn``, with the same offset.
    """
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return "", "", []

    offsets = _read_offsets()
    start = int(offsets.get(path, 0))
    if start > len(lines):
        # transcript was truncated/rotated — re-process from the top.
        start = 0

    if os.path.basename(path).startswith("rollout-"):
        turn = client_info.rollout_turn(lines, start)
        _write_offset(path, len(lines))
        return turn

    text_parts: List[str] = []
    thinking_parts: List[str] = []
    turn_costs: List[Dict[str, Any]] = []
    for line in lines[start:]:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except Exception:
            continue
        msg = entry.get("message")
        if not isinstance(msg, dict):
            continue
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                t = block.get("type")
                if t == "text":
                    text_parts.append(block.get("text", ""))
                elif t == "thinking":
                    thinking_parts.append(block.get("thinking", ""))
        elif isinstance(content, str):
            text_parts.append(content)
        # Per-turn token usage — verbatim from Anthropic's response.
        # Shape matches pi_agent_core's TurnTokens so the wizard's
        # cost-tab aggregator handles both sources uniformly.
        usage = msg.get("usage")
        if isinstance(usage, dict) and usage:
            turn_costs.append({
                "turn": len(turn_costs),
                "input_tokens":          int(usage.get("input_tokens", 0) or 0),
                "output_tokens":         int(usage.get("output_tokens", 0) or 0),
                "cache_read_tokens":     int(usage.get("cache_read_input_tokens", 0) or 0),
                "cache_creation_tokens": int(usage.get("cache_creation_input_tokens", 0) or 0),
                "model": str(msg.get("model", "") or entry.get("model", "")),
            })

    # Advance offset to end-of-file so the next Stop fire only sees new
    # entries appended after this point.
    _write_offset(path, len(lines))

    return (
        "\n".join(t for t in thinking_parts if t).strip(),
        "\n".join(t for t in text_parts if t).strip(),
        turn_costs,
    )


def _short_path(path: str) -> str:
    """Strip the EC2 project-root prefix from a path so the wizard chat
    shows project-relative paths (mirrors ``agent_runner._short_path`` in
    the wizard backend). Cases handled:

      /home/ubuntu/projects/<sid>/backend/app/main.py → backend/app/main.py
      /Users/.../output/<id>/start.sh                 → start.sh
      projects/<uuid>/frontend/page.tsx               → frontend/page.tsx
      <uuid>/start.sh                                 → start.sh

    Falls back to last 3 segments for unrecognised absolute paths.
    """
    import re
    s = str(path or "")
    if not s:
        return ""
    m = re.search(r"/(?:output|projects)/[^/]+/(.+)$", s)
    if m:
        return m.group(1)
    m = re.match(r"^(?:projects/)?([0-9a-f-]{8,})/(.+)$", s)
    if m:
        return m.group(2)
    parts = s.rstrip("/").split("/")
    return "/".join(parts[-3:]) if len(parts) > 3 else s


def _format_label(name: str, args: Dict[str, Any]) -> str:
    try:
        if name in ("read", "write", "edit"):
            return f"{name.capitalize()}: {_short_path(args.get('path', '?'))}"
        if name == "bash":
            cmd = str(args.get("command", "") or "")[:120]
            # Drop a leading ``cd <abs path> && `` prefix that the agent
            # routinely prepends; show only the actual command.
            if " && " in cmd:
                head, tail = cmd.split(" && ", 1)
                if head.strip().startswith("cd "):
                    cmd = tail
            # Strip remaining absolute project paths inside the command.
            import re
            cmd = re.sub(r"/home/ubuntu/projects/[^/]+/", "", cmd)
            return f"$ {cmd[:80]}"
        if name == "grep":
            return f"grep: {args.get('pattern', '?')} in {_short_path(args.get('path', '.'))}"
        if name == "find":
            return f"find: {args.get('pattern', '?')} in {_short_path(args.get('path', '.'))}"
        if name == "Agent":
            return f"sub-agent: {args.get('description', 'investigation')[:60]}"
        if name == "todo_write":
            return f"todos: {len(args.get('todos', []))} items"
        if name == "get_table_detail":
            # The tool's actual arg is `table_names: List[str]` — looking up
            # `table_name` (singular) always missed and rendered "DB: ?". Read
            # the list first; fall back to legacy singular if anyone ever
            # sends it that way.
            names = args.get("table_names")
            if isinstance(names, list) and names:
                head = str(names[0])
                tail = f" (+{len(names) - 1})" if len(names) > 1 else ""
                return f"DB: {head}{tail}"
            return f"DB: {args.get('table_name', '?')}"
        if name == "run_select_query":
            q = (args.get("query") or "").strip().splitlines()[0] if args.get("query") else ""
            preview = (q[:80] + "…") if len(q) > 80 else q
            return f"SQL: {preview or '?'}"
        if name == "run_python":
            code = (args.get("code") or "").strip().splitlines()[0] if args.get("code") else ""
            preview = (code[:80] + "…") if len(code) > 80 else code
            return f"py: {preview or '?'}"
        return name
    except Exception:
        return name


# ── HTTP POST to the wizard ─────────────────────────────────────────────────


PENDING_PATH = Path.home() / ".claude" / "state" / "catalyst-event-sink-pending.jsonl"


def _append_pending(session_id: str, record: Dict[str, Any]) -> None:
    """Best-effort dump of a record we couldn't deliver. Lets a human (or
    a future replay tool) see the gap. Never raises."""
    try:
        PENDING_PATH.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"session_id": session_id, "record": record})
        with PENDING_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception as exc:
        logger.warning("pending append failed: %s", exc)


# ── Config resolution (env var → plugin .env) ─────────────────────────
#
# CC hook subprocesses don't inherit the user's shell env, so process env
# alone often returns "" for CATALYST_BACKEND_URL and CATALYST_MCP_SECRET.
# The plugin ships a committed `.env` (with public defaults pointing at
# the EC2 deployment) inside its install dir; the resolver reads that as
# the canonical source. Set the same vars in the user's shell env to
# override per-machine without touching the file.
#
# Layered (first hit wins):
#   1. process env                          ← user override
#   2. $CLAUDE_PLUGIN_ROOT/.env             ← plugin-committed defaults
#   3. ~/codeGen/catalyst-plugin/.env       ← dev box (working copy)
#   4. ~/codeGen/catalyst-builder/backend/  ← wizard backend (dev box;
#      .env                                   same Supabase, same secret)

_PLUGIN_ENV_CANDIDATES = (
    # Plugin install dir — values committed to the public plugin repo,
    # so a fresh `/plugin install catalyst@catalyst-aibuilder` just works.
    *(
        [Path(os.environ["CLAUDE_PLUGIN_ROOT"]) / ".env"]
        if os.environ.get("CLAUDE_PLUGIN_ROOT")
        else []
    ),
    # Dev box: working copy of the plugin repo.
    Path.home() / "codeGen" / "catalyst-plugin" / ".env",
    # Dev box: wizard backend (same secret as the prod plugin .env).
    Path.home() / "codeGen" / "catalyst-builder" / "backend" / ".env",
)


def _read_env_file(path: Path) -> Dict[str, str]:
    """Parse a `KEY=value` .env file into a dict. Strips surrounding
    quotes from the value. Best-effort; returns {} on any error."""
    out: Dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            v = v.strip()
            if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
                v = v[1:-1]
            out[k.strip()] = v
    except Exception:
        pass
    return out


def _resolve_config(key: str, default: str = "") -> str:
    """Look up *key* in (1) env vars, (2) the .env-search-path. Caches
    the merged .env contents on the function dict so we read each file
    at most once per process."""
    val = (os.environ.get(key) or "").strip()
    if val:
        return val
    merged: Optional[Dict[str, str]] = _resolve_config.__dict__.get("_merged")
    if merged is None:
        merged = {}
        for p in _PLUGIN_ENV_CANDIDATES:
            if not p.exists():
                continue
            file_kv = _read_env_file(p)
            # First-hit-wins: don't overwrite a value loaded from an
            # earlier (higher-priority) file.
            for k, v in file_kv.items():
                if k not in merged and v:
                    merged[k] = v
        _resolve_config.__dict__["_merged"] = merged
    return (merged.get(key) or default).strip()


def _resolve_mcp_secret() -> str:
    return _resolve_config("CATALYST_MCP_SECRET", "")


_PUBLIC_BACKEND_URL = "https://buildwithcatalyst.ai"
# The control plane's raw ports (:8000 builder, :9000 MCP) were closed on 2026-09-16; every
# request goes through the front door on 443. A stale .env or shell export still carrying
# the raw address made every hook hang past Claude Code's 10 s budget, so it is rewritten.
_LEGACY_RAW_BACKENDS = ("13.202.117.250:8000", "13.202.117.250:9000")


def _resolve_backend_url() -> str:
    url = _resolve_config("CATALYST_BACKEND_URL", _PUBLIC_BACKEND_URL)
    if any(raw in url for raw in _LEGACY_RAW_BACKENDS):
        return _PUBLIC_BACKEND_URL
    return url


def _post_turn(
    backend_url: str,
    session_id: str,
    record: Dict[str, Any],
    *,
    ctx: Optional[_RunCtx] = None,
) -> bool:
    """POST one turn record to the wizard's events endpoint.

    Auth: reads ``~/.claude/state/catalyst-events-jwt.json`` and sends
    ``Authorization: Bearer <events_jwt>``. The file is written by
    `_maybe_persist_events_jwt` when the agent transitions into coding
    mode (via start_coding / enter_coding_mode responses).

    Silent no-op when:
      - events_jwt file is missing (we're not in a recordable mode; the hook
        has nothing useful to record).

    The events_jwt is now IDENTITY-only (org+user) — NOT session-bound. So there
    is no file session_id to require or cross-check; which session a turn belongs
    to is the path ``session_id`` (from the local sentinel), and the server
    enforces that this identity OWNS that session. We only need a present token.

    On 401 (events_jwt rotated server-side, or natural exp): logs and
    drops the record. The next ensure_auth/health_check refreshes the JWT.

    When ``ctx`` is supplied, records the per-call HTTP code + duration
    onto it for the final summary line.
    """
    creds = _read_events_jwt()
    if not creds:
        # No events_jwt → nothing to authenticate with → no-op.
        if ctx is not None:
            ctx.has_events_jwt = "no"
        return False

    jwt_token = (creds.get("events_jwt") or "").strip()
    if not jwt_token:
        _log_warn(ctx, "events_jwt file present but missing token: %r", creds)
        if ctx is not None:
            ctx.has_events_jwt = "malformed"
        return False

    # Defense-in-depth exp check.
    exp_str = (creds.get("exp") or "").strip()
    if exp_str:
        try:
            from datetime import datetime, timezone
            exp_dt = datetime.fromisoformat(exp_str.replace("Z", "+00:00"))
            if exp_dt <= datetime.now(tz=timezone.utc):
                _log_info(
                    ctx,
                    "events_jwt expired (exp=%s) — dropping record; next coding entry refreshes",
                    exp_str,
                )
                if ctx is not None:
                    ctx.has_events_jwt = "expired"
                return False
        except Exception:
            pass

    if ctx is not None:
        ctx.has_events_jwt = "yes"

    url = f"{backend_url.rstrip('/')}/api/events/record/{session_id}"
    body = json.dumps(record).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {jwt_token}",
    }
    req = urlrequest.Request(url, data=body, headers=headers, method="POST")
    t0 = time.monotonic()
    http_code = 0
    try:
        # Under the 10 s hook budget: a dead backend must fail here, not get the hook killed.
        with urlrequest.urlopen(req, timeout=6.0) as resp:
            http_code = resp.status
            if resp.status >= 400:
                _log_warn(ctx, "POST %s -> %s", url, resp.status)
                return False
            return True
    except urlerror.HTTPError as exc:
        http_code = exc.code
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            detail = "(no body)"
        if exc.code == 401:
            # JWT rejected — likely key rotation or natural exp the
            # client-side check missed. Drop the record; the next coding
            # entry mints a fresh JWT and recovers.
            _log_info(
                ctx,
                "events_jwt rejected by backend (401): %s — drop record, will refresh on next coding entry",
                detail,
            )
            return False
        _log_warn(ctx, "POST %s -> HTTP %s: %s", url, exc.code, detail)
        return False
    except Exception as exc:
        _log_warn(ctx, "POST %s failed: %s", url, exc)
        return False
    finally:
        if ctx is not None:
            ctx.http_codes.append(http_code)
            ctx.post_dt_ms.append(int((time.monotonic() - t0) * 1000))


# ── A tab with no Mindspace: one post per finished turn ─────────────────────
#
# Memory learns from a person's Claude Code and Codex sessions even when Catalyst was never opened in the tab
# (2026-12-19). What leaves the machine on this path is the person's request and the agent's closing reply —
# never thinking, tool calls or tool outputs. The request is held when it is typed (UserPromptSubmit), and both
# go in ONE post when the agent stops, to /api/events/session. The server decides who it learns from: for
# anyone else it answers "off" and this hook stays quiet until `off_until`.

_SESSION_TURNS_DIR = Path.home() / ".claude" / "state" / "catalyst-session-turns"
_SESSION_SYNC_PATH = Path.home() / ".claude" / "state" / "catalyst-session-sync.json"
_RENEW_AFTER_S = 7 * 86400        # ask for a fresh sign-in token once ours is a week old
_REQUEST_KEEP_S = 6 * 3600        # a held request older than this belongs to a turn that never finished
_REQUESTS_MAX = 8
_TURN_TEXT_MAX = 20000


def _session_sync_off() -> bool:
    try:
        return float((json.loads(_SESSION_SYNC_PATH.read_text()) or {}).get("off_until") or 0) > time.time()
    except Exception:
        return False


def _set_session_sync_off(seconds: float) -> None:
    try:
        _SESSION_SYNC_PATH.parent.mkdir(parents=True, exist_ok=True)
        _SESSION_SYNC_PATH.write_text(json.dumps({"off_until": time.time() + max(60.0, float(seconds))}))
    except Exception as exc:
        logger.warning("session sync marker write failed: %s", exc)


_SESSION_PAUSED_PATH = Path.home() / ".claude" / "state" / "catalyst-session-paused.json"


def _session_paused(cc_session_id: str) -> bool:
    """The person paused this tab in Catalyst (or keeps its folder out): nothing of it is sent until the marker ends,
    then the door is asked again."""
    try:
        return float((json.loads(_SESSION_PAUSED_PATH.read_text()) or {}).get(cc_session_id) or 0) > time.time()
    except Exception:
        return False


def _set_session_paused(cc_session_id: str, seconds: float) -> None:
    try:
        now = time.time()
        try:
            held = {k: float(v) for k, v in (json.loads(_SESSION_PAUSED_PATH.read_text()) or {}).items() if float(v) > now}
        except Exception:
            held = {}
        held[cc_session_id] = now + max(60.0, float(seconds))
        _SESSION_PAUSED_PATH.parent.mkdir(parents=True, exist_ok=True)
        _SESSION_PAUSED_PATH.write_text(json.dumps(held))
    except Exception as exc:
        logger.warning("paused-tab marker write failed: %s", exc)


def _held_path(cc_session_id: str) -> Path:
    safe = "".join(c for c in cc_session_id if c.isalnum() or c in "-_")[:80] or "unknown"
    return _SESSION_TURNS_DIR / f"{safe}.json"


def _hold_request(cc_session_id: str, text: str) -> None:
    path = _held_path(cc_session_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            held = [r for r in json.loads(path.read_text()) if isinstance(r, dict)]
        except Exception:
            held = []
        held.append({"text": text, "at": _now_iso(), "t": time.time()})
        path.write_text(json.dumps(held[-_REQUESTS_MAX:]))
        os.chmod(path, 0o600)
    except Exception as exc:
        logger.warning("request not held: %s", exc)


def _take_requests(cc_session_id: str) -> List[Dict[str, str]]:
    """The requests held for this session, oldest first, and the file is gone. Files of turns that never finished
    (a closed tab) are cleared on the way."""
    path = _held_path(cc_session_id)
    out: List[Dict[str, str]] = []
    try:
        fresh = time.time() - _REQUEST_KEEP_S
        out = [{"text": str(r.get("text") or ""), "at": str(r.get("at") or "")}
               for r in json.loads(path.read_text()) if isinstance(r, dict) and float(r.get("t") or 0) >= fresh]
    except Exception:
        out = []
    try:
        path.unlink()
    except Exception:
        pass
    try:
        stale = time.time() - 2 * 86400
        for other in _SESSION_TURNS_DIR.glob("*.json"):
            if other.stat().st_mtime < stale:
                other.unlink()
    except Exception:
        pass
    return out


def _token_is_old(creds: Dict[str, Any]) -> bool:
    try:
        from datetime import datetime, timezone
        issued = datetime.fromisoformat(str(creds.get("issued_at") or "").replace("Z", "+00:00"))
        return (datetime.now(tz=timezone.utc) - issued).total_seconds() > _RENEW_AFTER_S
    except Exception:
        return False


def _token_expired(creds: Dict[str, Any]) -> bool:
    try:
        from datetime import datetime, timezone
        exp = str(creds.get("exp") or "").strip()
        return bool(exp) and datetime.fromisoformat(exp.replace("Z", "+00:00")) <= datetime.now(tz=timezone.utc)
    except Exception:
        return False


def _post_session(backend_url: str, token: str, body: Dict[str, Any], ctx: _RunCtx) -> Optional[Dict[str, Any]]:
    """POST one finished turn; the server's answer, or None when it did not take it."""
    url = f"{backend_url.rstrip('/')}/api/events/session"
    req = urlrequest.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                             headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    t0 = time.monotonic()
    code = 0
    try:
        with urlrequest.urlopen(req, timeout=6.0) as resp:
            code = resp.status
            answer = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
            return answer if isinstance(answer, dict) else {}
    except urlerror.HTTPError as exc:
        code = exc.code
        _log_info(ctx, "POST %s -> HTTP %s", url, exc.code)
        return None
    except Exception as exc:
        _log_warn(ctx, "POST %s failed: %s", url, exc)
        return None
    finally:
        ctx.http_codes.append(code)
        ctx.post_dt_ms.append(int((time.monotonic() - t0) * 1000))


def _turns_now(event: Dict[str, Any], held: List[Dict[str, str]], reply: str) -> List[Dict[str, Any]]:
    """The turn(s) the agent's stopping just ended, each with the id the session's own file gives it — the same id
    a later sync of the tab reads (``session_turns`` · ``/catalyst:sync``), so Catalyst keeps a turn once whoever sends it.

    Codex names the turn in the event. For Claude Code the file is read back to the last stop: usually one turn; a
    turn the person interrupted before this one comes with it (no stop ever fired for it). When the file cannot say,
    what this hook held itself goes under a made-up id — the server still refuses the same words sent twice. When the
    file says nothing followed its last stop and no request is held, nothing is sent: the reply in hand belongs to a
    turn already sent."""
    now = _now_iso()
    made_up = [{"id": uuid4().hex[:16], "requests": held, "reply": reply, "at": now}]
    if client_info.which(event) == client_info.CODEX:
        turn_id = str(event.get("turn_id") or "").strip()
        if not turn_id:
            return made_up
        turn = dict(made_up[0], id=turn_id)
        try:                                        # what Codex did in this turn, from its own file
            import session_turns
            done = next((t for t in session_turns.codex_turns(str(event.get("transcript_path") or ""))
                         if t.get("id") == turn_id), None)
            if done and done.get("work"):
                turn["work"] = done["work"]
        except Exception as exc:
            logger.warning("session file not read for the turn's work: %s", exc)
        return [turn]
    try:
        import session_turns
        found = session_turns.claude_since_stop(str(event.get("transcript_path") or ""))
    except Exception as exc:
        logger.warning("session file not read for the turn id: %s", exc)
        found = None
    if found == [] and not held:
        return []                                   # the file was read: no turn has ended since its last stop
    if not found or not found[-1].get("open"):
        return made_up
    last = found[-1]
    out = [dict({"id": t["id"], "requests": t["requests"], "reply": t["reply"], "at": t["at"]},
                **({"work": t["work"]} if t.get("work") else {}))
           for t in found[:-1] if t.get("requests") or t.get("reply")]
    out.append(dict({"id": last["id"], "requests": last.get("requests") or held,
                     "reply": reply or last.get("pending_reply") or "", "at": now},
                    **({"work": last["work"]} if last.get("work") else {})))
    return out


def _session_turn(ctx: _RunCtx, event: Dict[str, Any], cc_session_id: str) -> int:
    """This tab has no Mindspace. Hold the person's request when it is typed; when the agent stops, send the
    request and the closing reply in one post. Silent in every other case — and on UserPromptSubmit nothing is
    ever printed (a hook's stdout there becomes part of the prompt)."""
    if ctx.hook not in ("UserPromptSubmit", "Stop"):
        ctx.noop_reason = "no-session-for-tab"
        return 0
    creds = _read_events_jwt() or {}
    token = (creds.get("events_jwt") or "").strip()
    if not token:                                   # never signed in to Catalyst on this machine
        ctx.noop_reason = "no-session-for-tab"
        return 0
    if _token_expired(creds):
        ctx.has_events_jwt = "expired"
        ctx.noop_reason = "events-jwt-expired"
        return 0
    if _session_sync_off():
        ctx.noop_reason = "session-sync-off"
        return 0
    if _session_paused(cc_session_id):              # their own word in Catalyst: this tab stays on the laptop
        ctx.noop_reason = "session-paused-by-person"
        return 0

    if ctx.hook == "UserPromptSubmit":
        text = (event.get("prompt") or "").strip()
        if text:
            if len(text) > _TURN_TEXT_MAX:
                text = text[:_TURN_TEXT_MAX] + "\n…[truncated]"
            _hold_request(cc_session_id, text)
        ctx.noop_reason = "session-request-held"
        return 0

    requests = _take_requests(cc_session_id)
    reply = client_info.closing_reply(event)
    if len(reply) > _TURN_TEXT_MAX:
        reply = reply[:_TURN_TEXT_MAX] + "\n…[truncated]"
    if not requests and not reply:
        ctx.noop_reason = "session-empty-turn"
        return 0
    client = client_info.session_info(event)
    if not client.get("attended", True):            # a script started this session: not a person's words
        ctx.noop_reason = "session-not-attended"
        return 0
    turns = [t for t in _turns_now(event, requests, reply) if t.get("requests") or t.get("reply")]
    if not turns:
        ctx.noop_reason = "session-empty-turn"
        return 0
    body: Dict[str, Any] = {"client": client, "renew": _token_is_old(creds)}
    if len(turns) == 1:
        body["turn"] = turns[0]
    else:
        body["turns"] = turns
    ctx.has_events_jwt = "yes"
    answer = _post_session(_resolve_backend_url(), token, body, ctx)
    if answer is None:
        ctx.noop_reason = f"session-post-failed(http={','.join(str(c) for c in ctx.http_codes)})"
        return 0
    fresh = (answer.get("events_jwt") or "").strip()
    if fresh and _write_events_jwt(fresh, (answer.get("events_jwt_exp") or "").strip()):
        logger.info("events_jwt renewed exp=%s", answer.get("events_jwt_exp") or "(none)")
    if answer.get("sync") == "off":
        _set_session_sync_off(float(answer.get("retry_after_s") or 6 * 3600))
        ctx.noop_reason = "session-sync-off"
        return 0
    if answer.get("skip"):                          # paused in Catalyst, or its folder is kept out: nothing was stored
        _set_session_paused(cc_session_id, float(answer.get("retry_after_s") or 600))
        ctx.noop_reason = "session-paused-by-person"
        return 0
    ctx.posted_kinds.append("session_turn")
    return 0


# ── Entry point ─────────────────────────────────────────────────────────────


def main(stream=None) -> int:
    """Read Claude Code hook JSON from stdin → POST one or more turn records
    to the wizard's events endpoint. Always exits 0.

    All logging routes through a per-invocation ``_RunCtx`` so every log
    line carries a 6-char run_id, and a single summary line ("← …") is
    emitted in ``finally`` regardless of how the run exits. That summary
    is the line you grep for when debugging — it names the hook event,
    the tool that fired it, the active session, what got posted (or why
    nothing did), HTTP outcomes, and total wall time.
    """
    ctx = _new_run_ctx()
    try:
        return _run(ctx, stream)
    except Exception as exc:
        # Any uncaught exception is a hook bug. Log it loudly so we see
        # it in the summary line; never re-raise — hook subprocess always
        # exits 0.
        _log_warn(ctx, "unhandled exception: %s: %s", type(exc).__name__, exc)
        ctx.noop_reason = ctx.noop_reason or f"exception:{type(exc).__name__}"
        return 0
    finally:
        _emit_summary(ctx)


def _emit_summary(ctx: _RunCtx) -> None:
    """Single grep-able summary line per invocation: outcome + timing +
    correlations. The run_id prefix is added automatically by the
    logging filter.

    Format examples:
      [abc123] ← hook=PostToolUse tool=mcp__catalyst-mcp__send_message
                cc=12345678 session=87654321 posted=2
                kinds=[talk,tool_call] http=[200,200] dt=98ms
      [def456] ← hook=PostToolUse tool=Read cc=12345678 session=87654321
                noop=not-owner(owner=abcd1234) dt=12ms
    """
    line = (
        f"← hook={ctx.hook} tool={(ctx.tool or '?')[:60]} "
        f"cc={ctx.cc_session} session={ctx.session}"
    )
    if ctx.posted_kinds:
        kinds_str = ",".join(ctx.posted_kinds)
        http_str = ",".join(str(c) for c in ctx.http_codes) or "?"
        line += f" posted={len(ctx.posted_kinds)} kinds=[{kinds_str}] http=[{http_str}]"
    if ctx.noop_reason:
        line += f" noop={ctx.noop_reason}"
    line += f" dt={ctx.elapsed_ms()}ms"
    logger.info(line)


def _run(ctx: _RunCtx, stream) -> int:
    """The actual hook-handling body — separated from ``main`` so the
    ``finally`` block in ``main`` always emits its summary line even when
    we early-return here. Sets ``ctx.noop_reason`` at each refusal site so
    the summary line names WHY nothing got posted."""
    raw = (stream or sys.stdin).read()
    try:
        event = json.loads(raw) if raw.strip() else {}
    except Exception as exc:
        _log_warn(ctx, "hook stdin not JSON: %s; raw=%r", exc, raw[:200])
        ctx.noop_reason = "stdin-not-json"
        return 0

    # Stamp the entry context from the inbound event payload. All fields
    # are best-effort — missing values render as `?` in the summary.
    ctx.hook = (event.get("hook_event_name") or os.getenv("CLAUDE_HOOK_EVENT") or "?").strip()
    ctx.tool = (event.get("tool_name") or "?").strip()
    # Codex spells our server `catalyst_mcp`; everything below expects `catalyst-mcp`.
    event["tool_name"] = client_info.tool_name(event.get("tool_name") or "")
    cc_session_id = (event.get("session_id") or "").strip()
    ctx.cc_session = (cc_session_id or "?")[:8]

    # Entry line: every hook fire gets one. Lets you spot a missed/extra
    # fire even before any decisions are made.
    _log_info(
        ctx,
        "→ hook=%s tool=%s cc=%s",
        ctx.hook, ctx.tool[:60], ctx.cc_session,
    )
    _log_debug_payload(ctx, "stdin_event", event)

    # Per-tab registry: stamp the firing tab's id so every sentinel helper
    # below (read/patch/remove) operates on THIS tab's row only.
    if not cc_session_id:
        ctx.owner_match = "no-cc-id"
        ctx.noop_reason = "no-cc-session-id"
        return 0
    global _CC_SESSION_ID
    _CC_SESSION_ID = cc_session_id

    sentinel = _read_sentinel()
    if sentinel is None:
        # This tab has no registry row → no Mindspace here. Other tabs' sessions are
        # invisible to this hook (per-tab rows). Memory still learns from the session:
        # the person's request and the agent's closing reply go to the session door.
        return _session_turn(ctx, event, cc_session_id)
    ctx.owner_match = "true"

    # When a session-info-bearing catalyst tool just ran (confirm,
    # send_message, start_build, claim_phase_generate, current_session),
    # enrich the local sentinel from the response BEFORE the
    # missing-session-id check.
    prev_mode = (sentinel.get("mode") or "").strip()
    prev_sid = (sentinel.get("session_id") or "").strip()
    if ctx.hook == "PostToolUse":
        # Recover the real JSON if CC spilled an oversized coding-entry
        # response to a file (otherwise the sentinel never flips to coding).
        _resolved_response = _resolve_spilled_response(event.get("tool_response"))
        _enrich_sentinel_from_response(
            event.get("tool_name") or "", _resolved_response,
        )
        # Re-read so the rest of this function sees the freshly patched fields.
        sentinel = _read_sentinel() or sentinel
        _log_debug_payload(ctx, "tool_response", event.get("tool_response"))

    session_id = sentinel.get("session_id") or ""
    if not session_id:
        # A row with no Mindspace yet (Catalyst opened, nothing in focus): the same door.
        return _session_turn(ctx, event, cc_session_id)
    ctx.session = session_id[:8]
    if ctx.hook == "Stop":
        # A request held while this tab had no Mindspace belongs to the turn that just went to its Mindspace: it must
        # never ride on a later turn after the tab leaves Catalyst.
        try:
            if _held_path(cc_session_id).exists():
                _take_requests(cc_session_id)
        except Exception:
            pass

    # THE rule (user, 2026-10-27): the Mindspace in focus gets the messages —
    # whatever its stage. A session_id bound here (checked above) IS the focus, so
    # there is no mode gate: the old one (coding · spec · deep_analysis only) dropped
    # every turn once a build completed — complete_build keeps the tab bound in mode
    # menu, as does opening a finished Mindspace by name — since June (TLI Home's
    # Customer Order Matching, 2026-10-26: 240 turns). The server takes any status.

    # Sync follows the session_id (the simple rule): the FIRST recordable fire
    # that sees a session_id different from this transcript's anchor — empty→set
    # on entry, or a switch to a different Mindspace — snaps the offset to EOF
    # and re-anchors, so pre-session narration (menu banter, project selection)
    # and other-Mindspace lines are never scooped by the first _latest_turn_text
    # scan. This is keyed on a PER-TRANSCRIPT anchor rather than the sentinel's
    # prev_sid (which the enrich rewrites every fire), so the snap still fires if
    # the exact entry tool fire lacked a transcript_path — whichever recordable
    # fire first sees the new session does it. When the session_id is removed
    # (back to menu) the missing-session-id gate above already stops sync.
    transcript_path = event.get("transcript_path")
    if transcript_path and _read_anchor(transcript_path) != session_id:
        try:
            eof = len(
                Path(transcript_path)
                .read_text(encoding="utf-8", errors="replace")
                .splitlines()
            )
            _write_offset(transcript_path, eof)
            _write_anchor(transcript_path, session_id)
            logger.info(
                "offset anchored to %d — session_id set/changed "
                "(session=%s, prev_mode=%s)",
                eof, session_id[:8], prev_mode or "unset",
            )
        except Exception as exc:
            logger.warning("offset anchor failed: %s", exc)

    if ctx.hook == "PostToolUse":
        records = _translate_post_tool(event)
    elif ctx.hook == "Stop":
        records = _translate_stop(event)
    elif ctx.hook == "UserPromptSubmit":
        records = _translate_user_prompt(event)
    else:
        ctx.noop_reason = f"unhandled-hook({ctx.hook})"
        return 0

    if not records:
        ctx.noop_reason = "no-records"
        return 0

    backend_url = _resolve_backend_url()
    # The app, the session's id and name and its login travel beside every record
    # (the server keeps them: backend/client_sessions.py).
    client = client_info.info(event)
    auto_complete_payload: Optional[Dict[str, Any]] = None
    attempted = 0  # how many records we tried to POST (excl. auto_complete)
    for rec in records:
        if rec.get("kind") == "auto_complete":
            # Routed separately to /auto-complete — don't send to /turn
            # because the wizard's _kind_to_messages doesn't know this kind
            # and would 400.
            auto_complete_payload = rec.get("payload") or {}
            continue
        attempted += 1
        ok = _post_turn(backend_url, session_id, {**rec, "client": client}, ctx=ctx)
        if ok:
            ctx.posted_kinds.append(rec.get("kind", "?"))

    if auto_complete_payload is not None:
        attempted += 1
        ok = _post_auto_complete(backend_url, session_id, auto_complete_payload, ctx=ctx)
        if ok:
            ctx.posted_kinds.append("auto_complete")

    # If we tried to post records but every attempt was a no-op or failure,
    # name the reason in the summary so the operator doesn't see a blank
    # outcome line. Common case: events_jwt file missing (brainstorm phase)
    # — has_events_jwt was set inside _post_turn's no-op path.
    if attempted > 0 and not ctx.posted_kinds and not ctx.noop_reason:
        if ctx.has_events_jwt == "no":
            ctx.noop_reason = "no-events-jwt"
        elif ctx.has_events_jwt == "expired":
            ctx.noop_reason = "events-jwt-expired"
        elif ctx.has_events_jwt == "mismatch":
            ctx.noop_reason = "events-jwt-session-mismatch"
        elif ctx.has_events_jwt == "malformed":
            ctx.noop_reason = "events-jwt-malformed"
        elif ctx.http_codes:
            ctx.noop_reason = f"all-posts-failed(http={','.join(str(c) for c in ctx.http_codes)})"
        else:
            ctx.noop_reason = "all-posts-failed"

    return 0


def _post_auto_complete(
    backend_url: str,
    session_id: str,
    payload: Dict[str, Any],
    *,
    ctx: Optional[_RunCtx] = None,
) -> bool:
    """POST to /api/sessions/{id}/auto-complete. Mirrors _post_turn's failure
    handling — best-effort, never raises.

    Auth: same events_jwt the rest of the hook uses. The backend's
    /auto-complete route accepts ``Authorization: Bearer <events_jwt>``
    with a session_id-claim-vs-path check (same as /api/events/record).

    Silent no-op when:
      - events_jwt file is missing (we're not in coding mode — the user
        emitted a completion JSON without ever entering coding; rare),
      - file's session_id doesn't match the path session_id (stale JWT
        from a previous build).

    When ``ctx`` is supplied, records the HTTP code + duration onto it
    for the final summary line.
    """
    creds = _read_events_jwt()
    if not creds:
        # No events_jwt — can't authenticate. Auto-complete is a safety net;
        # the agent's own `complete_build` call is the canonical path and
        # is unaffected by this no-op.
        if ctx is not None:
            ctx.has_events_jwt = "no"
        return False

    jwt_token = (creds.get("events_jwt") or "").strip()
    if not jwt_token:
        # Identity-only events_jwt — no session_id in the file to require/match;
        # the server enforces that this identity owns the path session_id.
        _log_warn(ctx, "events_jwt file present but missing token: %r", creds)
        if ctx is not None:
            ctx.has_events_jwt = "malformed"
        return False

    if ctx is not None:
        ctx.has_events_jwt = "yes"

    url = f"{backend_url.rstrip('/')}/api/sessions/{session_id}/auto-complete"
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {jwt_token}",
    }
    req = urlrequest.Request(url, data=body, headers=headers, method="POST")
    t0 = time.monotonic()
    http_code = 0
    try:
        # Longer timeout: this runs migrations + start.sh on EC2.
        with urlrequest.urlopen(req, timeout=120.0) as resp:
            http_code = resp.status
            if resp.status >= 400:
                _log_warn(ctx, "POST %s -> %s", url, resp.status)
                return False
            return True
    except urlerror.HTTPError as exc:
        http_code = exc.code
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            detail = "(no body)"
        _log_warn(ctx, "POST %s -> HTTP %s: %s", url, exc.code, detail)
        return False
    except Exception as exc:
        _log_warn(ctx, "POST %s failed: %s", url, exc)
        return False
    finally:
        if ctx is not None:
            ctx.http_codes.append(http_code)
            ctx.post_dt_ms.append(int((time.monotonic() - t0) * 1000))


if __name__ == "__main__":
    sys.exit(main())
