#!/usr/bin/env python3
"""Sync a tab's past into Catalyst, on the person's word: the last 7 days of a Claude Code or Codex session that has
no Mindspace, sent once — only what Catalyst does not hold yet.

Nothing here runs by itself. The person asks (``/catalyst:sync``), sees their tabs of the last 7 days, and says which
ones to sync — tab by tab, as they need them (user, 2026-12-20: "let it be manual trigger and user can go tab by tab").

    --list              the tabs of the last 7 days that have no Mindspace: name, folder, when it was last worked in,
                        how many turns, how many of them Catalyst already holds. Each has a short id.
    --now --only IDS    sync those tabs in the background. IDS: short ids from the list, comma-separated;
                        ``this`` = the tab the command is run in; ``all`` = every tab on the list.
    --status            what the last sync did, and how far memory is with reading it: days read of days sent,
                        with an estimate of the time left
    --run --only IDS    do it in this process (what ``--now`` starts)
    --dry               the list without asking Catalyst anything

How a sync works
    1. the chosen sessions' own files are read (``session_turns``): each request the person typed and the agent's
       closing reply — never thinking, tool calls or tool outputs. Left out: a session a script started, a turn that
       ended with Catalyst open in the tab (it already went to its Mindspace), a turn still running.
    2. Catalyst is asked what it holds of those sessions (``POST /api/events/session/have``).
    3. only the missing turns are sent, marked as a catch-up (``POST /api/events/session``). A turn's id comes from
       the session's own file — the same id the live hook sends — so nothing is kept twice, however often a tab is
       synced.

One sync at a time per machine. It never raises: what happened is in the marker, read by ``--status``.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib import error as urlerror
from urllib import request as urlrequest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

DAYS = 7.0
STATE_PATH = Path.home() / ".claude" / "state" / "catalyst-session-catchup.json"
TURNS_A_POST = 40               # the server takes 60; a post also stays under POST_BYTES
POST_BYTES = 600_000
SESSIONS_A_CHECK = 200
RUNNING_FOR_S = 30 * 60         # a run older than this is taken for dead
SHORT = 8                       # a tab's short id: the start of its session id
DAY_S = 24 * 3600               # memory reads a synced tab a day at a time: 24 hours from the first line not yet read
READ_S = 180.0                  # how long one day's read is taken to last until this sync's own pace is known
READS_A_GO = 10                 # memory takes this many of them in one go; the rest follow with its hourly reads
START_S = 30.0                  # the reading starts about this long after the last post
APPS = {"claude_code": "Claude Code", "codex": "Codex"}


# ── the marker ───────────────────────────────────────────────────────────────

def read_state() -> Dict[str, Any]:
    try:
        got = json.loads(STATE_PATH.read_text())
        return got if isinstance(got, dict) else {}
    except Exception:
        return {}


def write_state(state: Dict[str, Any]) -> None:
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, indent=2))
        os.replace(tmp, STATE_PATH)
    except Exception:
        pass


def _alive(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def running(state: Dict[str, Any], now: Optional[float] = None) -> bool:
    now = time.time() if now is None else now
    return (state.get("state") == "running" and now - float(state.get("started") or 0) < RUNNING_FOR_S
            and _alive(state.get("pid")))


# ── the tabs on this machine ─────────────────────────────────────────────────

def this_tab() -> str:
    """The session the command is run in (Claude Code names it in the environment of what it runs)."""
    return str(os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip()


def chosen(only: Sequence[str], session_id: str) -> bool:
    """Is this session among the tabs the person named: ``all``, ``this``, or the start of its id."""
    for want in only:
        want = str(want or "").strip().lower()
        if want == "all" or (want == "this" and session_id and session_id == this_tab()):
            return True
        if len(want) >= 6 and want != "this" and session_id.lower().startswith(want):
            return True
    return False


def _since_iso(days: float, now: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime((time.time() if now is None else now) - days * 86400))


def gather(days: float = DAYS, only: Optional[Sequence[str]] = None) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """The sessions of the last ``days`` with at least one turn to offer → ``{client, turns, worked}`` (``client`` is
    the block the server takes: app, session id and name, login, folder), and what was left out, counted.
    ``only``: just the tabs the person named (``chosen``) — the other files are not read at all."""
    import client_info
    import session_turns as ST
    since = _since_iso(days)
    left = {"files": 0, "script_started": 0, "with_catalyst": 0, "still_running": 0}
    logins = {client_info.CLAUDE_CODE: client_info.claude_login(), client_info.CODEX: client_info.codex_login()}
    out: List[Dict[str, Any]] = []
    for app, path, worked in ST.session_files(days):
        codex = app == client_info.CODEX
        meta = ST.codex_meta(path) if codex else ST.claude_meta(path)
        sid = str(meta.get("session_id") or "")
        if not sid or (only is not None and not chosen(only, sid)):
            continue
        left["files"] += 1
        if not meta.get("attended", True):
            left["script_started"] += 1
            continue
        turns = []
        for t in (ST.codex_turns(path, since) if codex else ST.claude_turns(path, since)):
            if t.get("catalyst"):
                left["with_catalyst"] += 1
            elif t.get("open"):
                left["still_running"] += 1
            elif t.get("requests") or t.get("reply"):
                turns.append(dict({"id": t["id"], "requests": t["requests"], "reply": t["reply"], "at": t["at"]},
                                  **({"work": t["work"]} if t.get("work") else {})))
        if not turns:
            continue
        name = client_info.codex_session_name(sid) if codex else client_info.claude_session_name(sid, path)
        email, account = logins[app]
        out.append({"client": {"client": app, "session_id": sid,
                               "session_name": " ".join(str(name or "").split())[:client_info.NAME_CHARS],
                               "account_email": email, "account_id": account, "folder": meta.get("folder") or "",
                               "attended": True},
                    "turns": turns, "worked": worked})
    return out, left


def missing(turns: List[Dict[str, Any]], held: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The turns Catalyst does not hold: by id — and one it holds without its reply, now that the reply is here."""
    have = set(held.get("turns") or [])
    no_reply = set(held.get("no_reply") or [])
    return [t for t in turns if t["id"] not in have or (t["id"] in no_reply and t.get("reply"))]


def posts(turns: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """The turns in posts of at most ``TURNS_A_POST`` and about ``POST_BYTES``."""
    out: List[List[Dict[str, Any]]] = []
    cur: List[Dict[str, Any]] = []
    size = 0
    for t in turns:
        n = (len(t.get("reply") or "") + sum(len(r.get("text") or "") for r in t.get("requests") or []) + 200
             + (len(json.dumps(t["work"])) if t.get("work") else 0))
        if cur and (len(cur) >= TURNS_A_POST or size + n > POST_BYTES):
            out.append(cur)
            cur, size = [], 0
        cur.append(t)
        size += n
    if cur:
        out.append(cur)
    return out


# ── talking to Catalyst ──────────────────────────────────────────────────────

def _post(url: str, token: str, body: Dict[str, Any], timeout: float = 30.0) -> Optional[Dict[str, Any]]:
    req = urlrequest.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                             headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            got = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
            return got if isinstance(got, dict) else {}
    except urlerror.HTTPError as exc:
        return {"_http": exc.code}
    except Exception:
        return None


SIGNED_OUT = "No Catalyst sign-in on this machine yet. Open Catalyst once (/catalyst), then ask again."
OFF = "Catalyst does not learn from your sessions yet: memory is not on for you, or you switched this off in Wingman Preferences."
UNREACHABLE = "Catalyst could not be reached. Nothing was sent; ask again in a while — nothing is ever sent twice."


def _door() -> Tuple[str, str]:
    """``(server address, sign-in token)``; the token is "" when nobody is signed in on this machine."""
    import hook_record as HR
    creds = HR._read_events_jwt() or {}
    token = str(creds.get("events_jwt") or "").strip()
    return HR._resolve_backend_url().rstrip("/"), "" if HR._token_expired(creds) else token


def held_of(sessions: List[Dict[str, Any]], base: str, token: str, post=_post) -> Tuple[str, Dict[str, Any]]:
    """What Catalyst holds of these sessions → ``(answer, {"<app>:<session id>": {turns, no_reply} | {skip}})``.
    ``answer``: ``on`` · ``off`` (it does not learn from this person) · ``failed``."""
    held: Dict[str, Any] = {}
    for i in range(0, len(sessions), SESSIONS_A_CHECK) or [0]:
        asked = [{k: s["client"][k] for k in ("client", "session_id", "folder")} for s in sessions[i:i + SESSIONS_A_CHECK]]
        got = post(f"{base}/api/events/session/have", token, {"sessions": asked})
        if got is None or got.get("_http"):
            return "failed", held
        if got.get("sync") == "off":
            return "off", held
        held.update(got.get("sessions") or {})
    return "on", held


def run(only: Sequence[str], days: float = DAYS, post=_post, pause: float = 0.05) -> Dict[str, Any]:
    """Sync the tabs the person named, in this process. Returns (and saves) what it did."""
    now = time.time()
    state = read_state()
    if running(state, now) and int(state.get("pid") or 0) != os.getpid():
        return state
    state = {"state": "running", "pid": os.getpid(), "started": now, "only": list(only)}
    write_state(state)

    def finish(result: str, **more: Any) -> Dict[str, Any]:
        done = dict(state, state=result, finished=time.time(), **more)
        done.pop("pid", None)
        write_state(done)
        return done

    try:
        base, token = _door()
        if not token:
            return finish("signed_out", note=SIGNED_OUT)
        sessions, left = gather(days, only)
        names = [s["client"]["session_name"] or s["client"]["session_id"][:SHORT] for s in sessions]
        found = sum(len(s["turns"]) for s in sessions)
        answer, held = held_of(sessions, base, token, post)
        if answer == "failed":
            return finish("failed", tabs=names, found=found, left_out=left, note=UNREACHABLE)
        if answer == "off":
            return finish("off", tabs=names, found=found, left_out=left, note=OFF)
        sent = kept = kept_out = already = 0
        synced: List[Dict[str, Any]] = []
        for s in sessions:
            have = held.get(f"{s['client']['client']}:{s['client']['session_id']}") or {}
            if have.get("skip"):
                kept_out += 1
                continue
            synced.append({"client": s["client"]["client"], "session_id": s["client"]["session_id"],
                           "folder": s["client"]["folder"], "name": s["client"]["session_name"],
                           "turns": [[t["id"], t["at"]] for t in s["turns"]]})
            todo = missing(s["turns"], have)
            already += len(s["turns"]) - len(todo)
            for batch in posts(todo):
                got = post(f"{base}/api/events/session", token, {"client": s["client"], "catchup": True, "turns": batch})
                if got is None or got.get("_http"):
                    return finish("failed", tabs=names, found=found, sent=sent, kept=kept, already_held=already, left_out=left,
                                  note="Catalyst stopped answering part-way. Ask again to send the rest; nothing is sent twice.")
                if got.get("sync") == "off":
                    return finish("off", tabs=names, found=found, sent=sent, left_out=left, note=OFF)
                sent += len(batch)
                kept += int(got.get("kept") or 0)
                if pause:
                    time.sleep(pause)
        return finish("done", tabs=names, found=found, sent=sent, kept=kept, already_held=already,
                      tabs_kept_out=kept_out, left_out=left, days=days, synced=synced)
    except Exception as exc:  # noqa: BLE001 — a background job: say what happened in the marker, never raise
        return finish("failed", note=f"{type(exc).__name__}: {exc}"[:300])


# ── what the person sees ─────────────────────────────────────────────────────

def _when(at: float) -> str:
    return time.strftime("%d %b %H:%M", time.localtime(at))


def listing(days: float = DAYS, post=_post, ask: bool = True) -> str:
    """The tabs of the last ``days`` that have no Mindspace, the most recently worked first, each with its short id
    and how much of it Catalyst already holds (``ask`` False: without asking Catalyst)."""
    sessions, left = gather(days)
    if not sessions:
        return f"No session of the last {int(days)} days on this machine has a turn to sync."
    held: Dict[str, Any] = {}
    note = ""
    if ask:
        base, token = _door()
        if not token:
            return SIGNED_OUT
        answer, held = held_of(sessions, base, token, post)
        if answer == "off":
            return OFF
        if answer == "failed":
            note = "\n(Catalyst could not be reached just now, so what it already holds is not shown.)"
    here = this_tab()
    lines = [f"Tabs of the last {int(days)} days with no Mindspace — {len(sessions)}:"]
    for n, s in enumerate(sessions, 1):
        c = s["client"]
        have = held.get(f"{c['client']}:{c['session_id']}") or {}
        if have.get("skip"):
            state = "kept out of memory by you"
        elif not ask or note:
            state = ""
        else:
            lack = len(missing(s["turns"], have))
            state = ("all in Catalyst already" if not lack else
                     "none in Catalyst yet" if lack == len(s["turns"]) else f"{lack} not in Catalyst yet")
        parts = [f"{n:2d}. {c['session_name'] or 'Unnamed session'}" + (" (this tab)" if here and c["session_id"] == here else ""),
                 APPS.get(c["client"], c["client"]), f"folder {c['folder']}" if c["folder"] else "",
                 f"last worked {_when(s['worked'])}", f"{len(s['turns'])} turns", state, f"id {c['session_id'][:SHORT]}"]
        lines.append(" · ".join(p for p in parts if p))
    lines.append(f"Left out: {left['with_catalyst']} turns that ended with Catalyst open in the tab (already in their "
                 f"Mindspace), {left['script_started']} sessions a script started, {left['still_running']} turns still running.")
    return "\n".join(lines) + note


# ── how far memory is with reading it ────────────────────────────────────────

def _epoch(iso: str) -> float:
    try:
        import calendar
        return float(calendar.timegm(time.strptime(str(iso)[:19], "%Y-%m-%dT%H:%M:%S")))
    except Exception:
        return 0.0


def day_reads(times: Sequence[str]) -> int:
    """How many reads these turns make: memory reads a synced tab a day at a time — a new read starts 24 hours after
    the first line of the one before."""
    n, first = 0, None
    for at in sorted(_epoch(t) for t in times):
        if first is None or at - first >= DAY_S:
            n, first = n + 1, at
    return n


def _minutes(seconds: float) -> str:
    m = int(round(seconds / 60.0))
    return "under a minute" if m < 1 else "about a minute" if m == 1 else f"about {m} minutes" if m < 90 else f"about {round(m / 60.0, 1):g} hours"


def reading(state: Dict[str, Any], post=_post, now: Optional[float] = None) -> str:
    """One line a synced tab on how far memory is with reading it, and one with the time left. "" when the last sync
    sent nothing to read or Catalyst cannot say."""
    synced = [s for s in state.get("synced") or [] if s.get("turns")]
    if state.get("state") != "done" or not synced:
        return ""
    now = time.time() if now is None else now
    base, token = _door()
    if not token:
        return ""
    answer, held = held_of([{"client": s} for s in synced], base, token, post)
    if answer != "on":
        return "(Catalyst could not say just now how far memory is with reading it.)"
    lines: List[str] = []
    total = left = 0
    for s in synced:
        have = held.get(f"{s['client']}:{s['session_id']}") or {}
        waiting = set(have.get("waiting") or [])
        known = set(have.get("turns") or [])
        times = {tid: at for tid, at in s["turns"]}
        days = day_reads(list(times.values()))
        to_go = day_reads([at for tid, at in times.items() if tid in waiting or tid not in known])
        total, left = total + days, left + to_go
        name = s.get("name") or s["session_id"][:SHORT]
        lines.append(f'"{name}": ' + ("all read — it is in memory now" if not to_go else
                                      f"{days - to_go} of {days} day{'' if days == 1 else 's'} read"))
    if not left:
        return "\n".join(lines)
    done = total - left
    since = max(1.0, now - float(state.get("finished") or now) - START_S)
    each = since / done if done else READ_S                 # this sync's own pace once a day has been read
    soon = min(left, READS_A_GO)
    eta = _minutes(soon * each + (0 if done else max(0.0, START_S - (now - float(state.get("finished") or now)))))
    lines.append(f"Memory is reading it a day at a time, after today's work: {done} of {total} day{'' if total == 1 else 's'} read, {eta} left"
                 + (f" for the next {soon}; the other {left - soon} follow with its hourly reads." if left > soon else "."))
    return "\n".join(lines)


def start_in_background(only: Sequence[str]) -> bool:
    """This same script with ``--run``, detached from the session that asked."""
    try:
        import subprocess
        kw = {"creationflags": 0x00000008} if os.name == "nt" else {"start_new_session": True}   # DETACHED_PROCESS
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "--run", "--only", ",".join(only)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                         env=dict(os.environ), **kw)
        return True
    except Exception:
        return False


def describe(state: Dict[str, Any]) -> str:
    """The last sync in plain words (``--status``)."""
    what = state.get("state")
    if not what:
        return "No tab has been synced from this machine yet."
    when = _when(float(state.get("finished") or state.get("started") or 0))
    tabs = state.get("tabs") or []
    named = (", ".join(f'"{t}"' for t in tabs[:6]) + (f" and {len(tabs) - 6} more" if len(tabs) > 6 else "")) if tabs else "no tab"
    if what == "running":
        return f"A sync is running (started {when})."
    left = state.get("left_out") or {}
    if what == "done":
        return (f"Sync done ({when}) for {named}: {state.get('found', 0)} turns of the last "
                f"{int(float(state.get('days') or DAYS))} days, {state.get('sent', 0)} sent "
                f"({state.get('kept', 0)} lines new to Catalyst), {state.get('already_held', 0)} already there. Left out: "
                f"{left.get('with_catalyst', 0)} turns with Catalyst open in the tab, {left.get('still_running', 0)} still "
                f"running, {state.get('tabs_kept_out', 0)} tabs you keep out of memory.")
    return f"Sync {what} ({when}). {state.get('note') or ''}".strip()


def _only(argv: List[str]) -> List[str]:
    if "--only" not in argv:
        return []
    i = argv.index("--only")
    raw = argv[i + 1] if len(argv) > i + 1 else ""
    return [p.strip() for p in raw.replace(" ", ",").split(",") if p.strip()]


def main(argv: List[str]) -> int:
    mode = argv[1] if len(argv) > 1 else "--status"
    try:
        if mode == "--list":
            print(listing())
        elif mode == "--dry":
            print(listing(ask=False))
        elif mode == "--now":
            only = _only(argv)
            if not only:
                print("Say which tabs: --only <ids from --list, comma-separated> · this · all. Nothing was sent.")
            elif running(read_state()):
                print(describe(read_state()))
            elif start_in_background(only):
                print("Sync started in the background for: " + ", ".join(only) + ". `--status` says what it did.")
            else:
                print("The sync could not be started on this machine.")
        elif mode == "--run":
            only = _only(argv)
            if only:
                run(only)
        else:
            state = read_state()
            print(describe(state))
            more = reading(state)
            if more:
                print(more)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
