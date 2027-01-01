"""Syncing a tab's past on the person's word: its last 7 days, read back from the session's own file and sent once.

The session files below are written the way Claude Code and Codex write them (compact JSON, one entry a line).
stdlib only:
    ~/.pyenv/versions/mcp-env/bin/python -m pytest tests/test_session_catchup.py
"""
import json
import os
import pathlib
import sys
import time

import pytest

HOOKS = pathlib.Path(__file__).resolve().parent.parent / "hooks"
sys.path.insert(0, str(HOOKS))
import session_turns as ST  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"


def _line(entry):
    return json.dumps(entry, separators=(",", ":"))


def typed(uid, text, at, **more):
    return dict({"type": "user", "uuid": uid, "timestamp": at, "sessionId": SID, "origin": {"kind": "human"},
                 "message": {"role": "user", "content": [{"type": "text", "text": text}]}}, **more)


def said(text, at, uid="a"):
    return {"type": "assistant", "uuid": uid, "timestamp": at, "sessionId": SID,
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def tool(name, at):
    return {"type": "assistant", "uuid": "t", "timestamp": at, "sessionId": SID,
            "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "x", "name": name, "input": {}}]}}


def result(at):
    return {"type": "user", "uuid": "r", "timestamp": at, "sessionId": SID,
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x", "content": "TOOL OUTPUT"}]}}


def stop(at):
    return {"type": "system", "subtype": "stop_hook_summary", "timestamp": at, "sessionId": SID}


def _write(path, entries, quiet=True):
    path.write_text("\n".join(_line(e) for e in entries) + "\n")
    if quiet:                                       # nothing has written to it for a while: no turn is still running
        old = time.time() - 3600
        os.utime(path, (old, old))
    return str(path)


DAY = [
    {"type": "user", "uuid": "m0", "timestamp": "2026-12-19T09:00:00Z", "sessionId": SID, "entrypoint": "cli",
     "cwd": "/Users/pat/work/deployer", "isMeta": True, "message": {"role": "user", "content": "a skill's own text"}},
    typed("u1", "fix the deploy script", "2026-12-19T09:00:01Z"),
    said("Let me look.", "2026-12-19T09:00:02Z"),
    tool("Bash", "2026-12-19T09:00:03Z"),
    result("2026-12-19T09:00:04Z"),
    {"type": "assistant", "uuid": "th", "timestamp": "2026-12-19T09:00:05Z", "sessionId": SID,
     "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "PRIVATE THOUGHT"}]}},
    {"type": "queue-operation", "operation": "remove", "reason": "absorbed_mid_turn", "content": "and add a retry",
     "commandUuid": "q1", "timestamp": "2026-12-19T09:00:06Z", "sessionId": SID},
    {"type": "queue-operation", "operation": "remove", "reason": "absorbed_mid_turn", "content": "<task-notification>done</task-notification>",
     "commandUuid": "q2", "timestamp": "2026-12-19T09:00:06Z", "sessionId": SID},
    said("Fixed: it waits for the health check.", "2026-12-19T09:00:07Z"),
    stop("2026-12-19T09:00:08Z"),
    # a background task's notice wakes the agent: its reply has no request of the person's
    {"type": "user", "uuid": "n1", "timestamp": "2026-12-19T09:10:00Z", "sessionId": SID,
     "origin": {"kind": "task-notification"}, "message": {"role": "user", "content": "<task-notification>x</task-notification>"}},
    said("The background run passed.", "2026-12-19T09:10:01Z"),
    stop("2026-12-19T09:10:02Z"),
    # interrupted: no stop ever fires for it
    typed("u2", "now rewrite everything", "2026-12-19T09:20:00Z"),
    said("Starting on the rewrite.", "2026-12-19T09:20:01Z"),
    {"type": "user", "uuid": "i1", "timestamp": "2026-12-19T09:20:02Z", "sessionId": SID,
     "message": {"role": "user", "content": [{"type": "text", "text": "[Request interrupted by user]"}]}},
    {"type": "user", "uuid": "u3", "timestamp": "2026-12-19T09:21:00Z", "sessionId": SID, "origin": {"kind": "human"},
     "message": {"role": "user", "content": [{"type": "text", "text": "<ide_opened_file>The user opened deploy.sh</ide_opened_file>"},
                                             {"type": "text", "text": "no — only the health check"}]}},
    said("Only the health check then.", "2026-12-19T09:21:05Z"),
    stop("2026-12-19T09:21:06Z"),
]


def test_a_file_is_cut_into_turns_each_with_its_own_id(tmp_path):
    turns = ST.claude_turns(_write(tmp_path / f"{SID}.jsonl", DAY))

    assert [t["id"] for t in turns] == ["u1", "n1", "u2", "u3"]
    first, notice, interrupted, last = turns
    assert [r["text"] for r in first["requests"]] == ["fix the deploy script", "and add a retry"]    # typed mid-turn joins it
    assert first["reply"] == "Fixed: it waits for the health check." and first["at"] == "2026-12-19T09:00:07Z"
    assert notice["requests"] == [] and notice["reply"] == "The background run passed."
    assert [r["text"] for r in interrupted["requests"]] == ["now rewrite everything"] and interrupted["reply"] == ""
    assert [r["text"] for r in last["requests"]] == ["no — only the health check"]                   # the editor's block is not theirs
    sent = json.dumps(turns)
    assert "TOOL OUTPUT" not in sent and "PRIVATE THOUGHT" not in sent and "Let me look." not in sent
    assert "a skill's own text" not in sent and not any(t["open"] or t["catalyst"] for t in turns)
    assert ST.claude_turns(str(tmp_path / f"{SID}.jsonl"), since="2026-12-19T09:15:00") == turns[2:]


def test_reading_from_the_last_stop_gives_the_turn_the_same_id_as_reading_the_whole_file(tmp_path):
    """What the live hook does when the agent stops: the stop line is not written yet."""
    path = _write(tmp_path / f"{SID}.jsonl", DAY[:-1], quiet=False)

    now = ST.claude_since_stop(path)

    assert [t["id"] for t in now] == ["u2", "u3"]                 # the interrupted turn comes with the one that just ended
    assert now[0]["open"] is False and now[0]["reply"] == ""
    assert now[1]["open"] is True and now[1]["pending_reply"] == "Only the health check then."
    whole = ST.claude_turns(_write(tmp_path / f"{SID}.jsonl", DAY))
    assert [t["id"] for t in whole][-2:] == ["u2", "u3"]


def test_the_last_stop_out_of_reach_says_nothing_rather_than_guess(tmp_path, monkeypatch):
    monkeypatch.setattr(ST, "STOP_SCAN_BYTES", 64)
    path = _write(tmp_path / f"{SID}.jsonl", [stop("2026-12-19T08:00:00Z")] + [said("x" * 400, "2026-12-19T08:30:00Z")] * 40
                  + [typed("u9", "one more thing", "2026-12-19T09:00:00Z")], quiet=False)

    assert ST.claude_since_stop(path) is None
    assert ST.claude_since_stop(str(tmp_path / "missing.jsonl")) is None


def test_nothing_after_the_last_stop_is_an_empty_answer_and_the_live_hook_sends_nothing(tmp_path):
    """A stop with no turn behind it (the reply in hand is the last turn's, already sent): the file was read and says
    so, which is not the same as the file being unreadable."""
    import hook_record as HR
    path = _write(tmp_path / f"{SID}.jsonl", DAY, quiet=False)                   # ends on a stop line

    assert ST.claude_since_stop(path) == []
    assert HR._turns_now({"session_id": SID, "transcript_path": path}, [], "Only the health check then.") == []
    held = HR._turns_now({"session_id": SID, "transcript_path": path}, [{"text": "typed just now", "at": ""}], "an answer")
    assert len(held) == 1 and held[0]["requests"][0]["text"] == "typed just now"   # a held request is never lost


def test_a_turn_that_ended_with_catalyst_open_is_marked_and_end_takes_it_off_again(tmp_path):
    day = [typed("u1", "before catalyst", "2026-12-19T09:00:00Z"), said("ok", "2026-12-19T09:00:01Z"), stop("2026-12-19T09:00:02Z"),
           typed("u2", "/catalyst", "2026-12-19T09:10:00Z"), tool("mcp__plugin_catalyst_catalyst-mcp__open_scratchpad", "2026-12-19T09:10:01Z"),
           result("2026-12-19T09:10:02Z"), said("Catalyst is open.", "2026-12-19T09:10:03Z"), stop("2026-12-19T09:10:04Z"),
           typed("u3", "a question for Catalyst", "2026-12-19T09:20:00Z"), said("answer", "2026-12-19T09:20:01Z"), stop("2026-12-19T09:20:02Z"),
           typed("u4", "close it", "2026-12-19T09:30:00Z"), tool("mcp__plugin_catalyst_catalyst-mcp__end", "2026-12-19T09:30:01Z"),
           result("2026-12-19T09:30:02Z"), said("Closed.", "2026-12-19T09:30:03Z"), stop("2026-12-19T09:30:04Z"),
           typed("u5", "back to plain work", "2026-12-19T09:40:00Z"), said("sure", "2026-12-19T09:40:01Z"), stop("2026-12-19T09:40:02Z")]

    turns = ST.claude_turns(_write(tmp_path / f"{SID}.jsonl", day))

    assert [(t["id"], t["catalyst"]) for t in turns] == [("u1", False), ("u2", True), ("u3", True), ("u4", False), ("u5", False)]


def test_a_file_from_before_any_stop_hook_takes_what_was_said_before_the_next_request(tmp_path):
    day = [typed("u1", "first", "2026-12-19T09:00:00Z"), tool("Bash", "2026-12-19T09:00:01Z"), result("2026-12-19T09:00:02Z"),
           said("first done", "2026-12-19T09:00:03Z"),
           typed("u2", "second", "2026-12-19T09:10:00Z"), said("second done", "2026-12-19T09:10:01Z")]
    path = tmp_path / f"{SID}.jsonl"

    assert [(t["id"], t["reply"], t["open"]) for t in ST.claude_turns(_write(path, day))] == [
        ("u1", "first done", False), ("u2", "second done", False)]
    running = ST.claude_turns(_write(path, day, quiet=False))        # written a moment ago: the last turn may not be over
    assert [(t["id"], t["open"]) for t in running] == [("u1", False), ("u2", True)]


def test_a_line_carried_over_from_another_session_and_a_subagents_line_are_not_this_sessions(tmp_path):
    other = dict(typed("x1", "from the session this one was continued from", "2026-12-18T09:00:00Z"), sessionId="another")
    side = dict(typed("x2", "a subagent's own prompt", "2026-12-19T09:00:00Z"), isSidechain=True)
    day = [other, side, typed("u1", "mine", "2026-12-19T09:00:01Z"), said("ok", "2026-12-19T09:00:02Z"), stop("2026-12-19T09:00:03Z")]

    assert [t["id"] for t in ST.claude_turns(_write(tmp_path / f"{SID}.jsonl", day))] == ["u1"]


def _codex(path, entries, quiet=True):
    return _write(path, entries, quiet)


def test_a_codex_file_gives_each_turn_codexs_own_id(tmp_path):
    ev = lambda at, **p: {"timestamp": at, "type": "event_msg", "payload": p}  # noqa: E731
    day = [{"timestamp": "2026-12-19T09:00:00Z", "type": "session_meta", "payload": {"id": "cx-1", "cwd": "/Users/pat/work/api", "source": "cli"}},
           ev("2026-12-19T09:00:01Z", type="task_started", turn_id="turn-1"),
           {"timestamp": "2026-12-19T09:00:01Z", "type": "response_item", "payload": {"type": "message", "role": "user",
                                                                                     "content": [{"type": "input_text", "text": "AGENTS.md instructions"}]}},
           ev("2026-12-19T09:00:02Z", type="user_message", message="add the index"),
           {"timestamp": "2026-12-19T09:00:03Z", "type": "response_item", "payload": {"type": "function_call", "name": "shell", "arguments": "{}"}},
           ev("2026-12-19T09:00:09Z", type="task_complete", turn_id="turn-1", last_agent_message="Index added."),
           ev("2026-12-19T09:10:00Z", type="task_started", turn_id="turn-2"),
           ev("2026-12-19T09:10:01Z", type="user_message", message="open catalyst"),
           {"timestamp": "2026-12-19T09:10:02Z", "type": "response_item", "payload": {"type": "function_call", "name": "mcp__catalyst_mcp__open_scratchpad", "arguments": "{}"}},
           ev("2026-12-19T09:10:09Z", type="task_complete", turn_id="turn-2", last_agent_message="Open.")]
    path = _codex(tmp_path / "rollout-2026-12-19-cx-1.jsonl", day)

    turns = ST.codex_turns(path)

    assert [(t["id"], [r["text"] for r in t["requests"]], t["reply"], t["catalyst"]) for t in turns] == [
        ("turn-1", ["add the index"], "Index added.", False), ("turn-2", ["open catalyst"], "Open.", True)]
    assert "AGENTS.md" not in json.dumps(turns)
    assert ST.codex_meta(path) == {"client": "codex", "session_id": "cx-1", "folder": "api", "attended": True}
    scripted = _codex(tmp_path / "rollout-x.jsonl", [{"timestamp": "t", "type": "session_meta", "payload": {"id": "cx-2", "source": "exec"}}])
    assert ST.codex_meta(scripted)["attended"] is False


# ── syncing a tab, on the person's word ────────────────────────────────────────

OTHER = "99999999-8888-7777-6666-555555555555"


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A machine with two tabs a person worked in, one session a script started, and a Catalyst sign-in; ``server``
    keeps what is posted."""
    import hook_record as HR
    import session_catchup as SC
    claude = tmp_path / ".claude"
    project = claude / "projects" / "-Users-pat-work-deployer"
    project.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)                 # the command is run in the first tab
    monkeypatch.setattr(SC, "STATE_PATH", tmp_path / "sync.json")
    monkeypatch.setattr(HR, "_read_events_jwt", lambda: {"events_jwt": "j", "exp": "2030-01-01T00:00:00+00:00"})
    recent = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))
    plain = [dict(typed("u1", "fix the deploy script", recent), entrypoint="cli", cwd="/Users/pat/work/deployer"),
             said("Fixed.", recent), stop(recent),
             typed("u2", "add a retry", recent), said("Added.", recent), stop(recent)]
    _write(project / f"{SID}.jsonl", plain)
    other = [dict(typed("o1", "why is checkout slow", recent), entrypoint="cli", cwd="/Users/pat/work/shop", sessionId=OTHER),
             dict(said("The cart query.", recent), sessionId=OTHER), dict(stop(recent), sessionId=OTHER)]
    _write(project / f"{OTHER}.jsonl", other)
    scripted = [dict(typed("s1", "a script's prompt", recent), entrypoint="sdk-cli", cwd="/tmp/job", sessionId="sc"),
                dict(said("done", recent), sessionId="sc"), dict(stop(recent), sessionId="sc")]
    _write(project / "sc.jsonl", scripted)

    held, posted = {}, []
    read = server_read = set()                                        # the turn ids memory has read so far

    def server(url, token, body, timeout=30.0):
        posted.append((url.rsplit("/api/events/", 1)[-1], body))
        if url.endswith("/have"):
            return {"ok": True, "sync": "on", "sessions": {
                f"{s['client']}:{s['session_id']}": {"turns": sorted(held.get(s["session_id"], {})),
                                                     "no_reply": sorted(t for t, r in held.get(s["session_id"], {}).items() if not r),
                                                     "waiting": sorted(t for t in held.get(s["session_id"], {}) if t not in read)}
                for s in body["sessions"]}}
        room = held.setdefault(body["client"]["session_id"], {})
        for t in body["turns"]:
            room[t["id"]] = room.get(t["id"]) or bool(t["reply"])
        return {"ok": True, "kept": 2 * len(body["turns"])}
    server.read = server_read
    return SC, held, posted, server


def _sent(posted):
    return [(b["client"]["session_id"], [t["id"] for t in b["turns"]]) for kind, b in posted if kind == "session"]


def test_nothing_syncs_by_itself_and_nothing_without_a_tab_being_named(machine, capsys):
    SC, held, posted, server = machine
    hooks = json.loads((HOOKS / "hooks.json").read_text())
    assert "session_catchup" not in json.dumps(hooks)                 # no hook starts it: it is the person's command

    SC.main(["session_catchup.py", "--now"])
    assert "Say which tabs" in capsys.readouterr().out and posted == [] and SC.read_state() == {}

    assert SC.chosen(["this"], SID) and not SC.chosen(["this"], OTHER)
    assert SC.chosen([OTHER[:8]], OTHER) and not SC.chosen([OTHER[:8]], SID) and SC.chosen(["all"], OTHER)
    assert not SC.chosen(["9999"], OTHER)                             # too short to name one tab


def test_only_the_tab_the_person_named_is_read_and_sent(machine):
    SC, held, posted, server = machine

    done = SC.run(["this"], post=server, pause=0)

    assert done["state"] == "done" and done["tabs"] == [SID[:8]] and (done["found"], done["sent"]) == (2, 2)
    assert _sent(posted) == [(SID, ["u1", "u2"])]
    body = [b for kind, b in posted if kind == "session"][0]
    assert body["catchup"] is True and body["client"]["folder"] == "deployer"
    assert [s["session_id"] for kind, b in posted if kind == "session/have" for s in b["sessions"]] == [SID]
    sent = json.dumps(posted)
    assert "why is checkout slow" not in sent and "a script's prompt" not in sent and "/Users/pat" not in sent


def test_a_tab_synced_again_sends_nothing_and_another_tab_is_its_own_choice(machine):
    SC, held, posted, server = machine
    SC.run(["this"], post=server, pause=0)
    del posted[:]

    again = SC.run(["this"], post=server, pause=0)
    assert (again["sent"], again["already_held"]) == (0, 2) and _sent(posted) == []

    SC.run([OTHER[:8]], post=server, pause=0)
    assert _sent(posted) == [(OTHER, ["o1"])]


def test_only_what_catalyst_lacks_of_a_tab_is_sent(machine):
    SC, held, posted, server = machine
    held[SID] = {"u1": True}                                          # the live hook already sent the first turn
    first = SC.run(["all"], post=server, pause=0)
    assert (first["found"], first["sent"], first["already_held"]) == (3, 2, 1) and first["left_out"]["script_started"] == 1
    assert sorted(_sent(posted)) == sorted([(SID, ["u2"]), (OTHER, ["o1"])])

    del posted[:]
    held[SID]["u2"] = False                                           # held without its reply: sent again now that it is there
    SC.run(["this"], post=server, pause=0)
    assert _sent(posted) == [(SID, ["u2"])]


def test_the_list_names_each_tab_and_how_much_of_it_catalyst_holds(machine):
    SC, held, posted, server = machine
    held[SID] = {"u1": True}

    shown = SC.listing(post=server)

    assert "Tabs of the last 7 days with no Mindspace — 2:" in shown and "a script" not in shown
    mine = [line for line in shown.splitlines() if "(this tab)" in line][0]
    assert "folder deployer" in mine and "2 turns" in mine and "1 not in Catalyst yet" in mine and f"id {SID[:8]}" in mine
    theirs = [line for line in shown.splitlines() if f"id {OTHER[:8]}" in line][0]
    assert "folder shop" in theirs and "none in Catalyst yet" in theirs
    assert "1 sessions a script started" in shown and _sent(posted) == []       # looking sends nothing
    held[SID]["u2"] = True
    assert "all in Catalyst already" in SC.listing(post=server)


def test_a_tab_kept_out_memory_off_no_sign_in_and_no_answer_send_nothing(machine, monkeypatch):
    SC, held, posted, server = machine
    kept_out = SC.run(["this"], post=lambda u, t, b, timeout=30.0: {"sync": "on", "sessions": {f"claude_code:{SID}": {"skip": "blocked"}}}, pause=0)
    assert kept_out["state"] == "done" and kept_out["sent"] == 0 and kept_out["tabs_kept_out"] == 1
    assert "kept out of memory by you" in SC.listing(post=lambda u, t, b, timeout=30.0: {"sync": "on", "sessions": {
        f"claude_code:{SID}": {"skip": "blocked"}}})

    off = lambda u, t, b, timeout=30.0: {"sync": "off"}  # noqa: E731
    assert SC.run(["all"], post=off, pause=0)["state"] == "off" and SC.listing(post=off) == SC.OFF
    assert SC.run(["all"], post=lambda u, t, b, timeout=30.0: None, pause=0)["state"] == "failed"

    import hook_record as HR
    monkeypatch.setattr(HR, "_read_events_jwt", lambda: None)
    assert SC.run(["all"], post=server, pause=0)["state"] == "signed_out" and SC.listing(post=server) == SC.SIGNED_OUT
    assert posted == []


def test_the_status_says_how_many_days_memory_has_read_and_the_time_left(machine):
    SC, held, posted, server = machine
    done = SC.run(["all"], post=server, pause=0)
    at = done["finished"]

    start = SC.reading(SC.read_state(), server, now=at + 10)
    assert "0 of 1 day read" in start and "0 of 2 days read" in start and "left." in start     # two tabs, a day each
    assert "about 6 minutes left" in start                             # two reads at the assumed three minutes each

    server.read.update({"u1", "u2"})                                   # memory read the first tab, four minutes in
    mid = SC.reading(SC.read_state(), server, now=at + SC.START_S + 240)
    assert "all read — it is in memory now" in mid and "1 of 2 days read" in mid
    assert "about 4 minutes left" in mid                               # its own pace now: one read took four minutes

    server.read.add("o1")
    end = SC.reading(SC.read_state(), server, now=at + 900)
    assert end.count("all read — it is in memory now") == 2 and "left" not in end


def test_a_long_tab_counts_a_read_for_each_24_hours_and_says_what_waits_for_the_hourly_reads(machine):
    SC = machine[0]
    day = lambda d, h: f"2026-12-{d:02d}T{h:02d}:00:00Z"  # noqa: E731
    assert SC.day_reads([day(10, 9), day(10, 15), day(11, 8)]) == 1                 # within 24 hours of the first line
    assert SC.day_reads([day(10, 9), day(11, 10), day(13, 9)]) == 3
    assert SC.day_reads([]) == 0
    state = {"state": "done", "finished": 1000.0, "synced": [
        {"client": "claude_code", "session_id": f"s{i}", "folder": "", "name": f"tab {i}", "turns": [[f"t{i}", day(10, 9)]]}
        for i in range(14)]}
    nothing_read = lambda u, t, b, timeout=30.0: {"sync": "on", "sessions": {  # noqa: E731
        f"claude_code:s{i}": {"turns": [f"t{i}"], "no_reply": [], "waiting": [f"t{i}"]} for i in range(14)}}
    line = SC.reading(state, nothing_read, now=1010.0).splitlines()[-1]
    assert "0 of 14 days read" in line and "for the next 10; the other 4 follow with its hourly reads" in line
    assert SC.reading({"state": "failed", "synced": state["synced"]}, nothing_read) == ""     # nothing to report on
    assert "could not say" in SC.reading(state, lambda u, t, b, timeout=30.0: None, now=1010.0)


def test_posts_stay_small(machine):
    SC = machine[0]
    turns = [{"id": str(i), "requests": [{"text": "x" * 20000, "at": ""}], "reply": "y" * 20000, "at": ""} for i in range(100)]
    cut = SC.posts(turns)
    assert sum(len(p) for p in cut) == 100 and all(len(p) <= SC.TURNS_A_POST for p in cut)
    assert all(sum(len(t["reply"]) + len(t["requests"][0]["text"]) for t in p) <= SC.POST_BYTES for p in cut)


def test_the_live_hook_sends_the_turn_under_the_files_own_id(tmp_path):
    import hook_record as HR
    path = _write(tmp_path / f"{SID}.jsonl", DAY[:-1], quiet=False)

    turns = HR._turns_now({"session_id": SID, "transcript_path": path}, [{"text": "held by the hook", "at": ""}], "Only the health check then.")

    assert [(t["id"], [r["text"] for r in t["requests"]], t["reply"]) for t in turns] == [
        ("u2", ["now rewrite everything"], ""), ("u3", ["no — only the health check"], "Only the health check then.")]
    codex = HR._turns_now({"turn_id": "turn-7", "transcript_path": "rollout-x.jsonl"}, [{"text": "q", "at": ""}], "r")
    assert [(t["id"], t["requests"], t["reply"]) for t in codex] == [("turn-7", [{"text": "q", "at": ""}], "r")]
    unknown = HR._turns_now({"session_id": "s", "transcript_path": str(tmp_path / "missing.jsonl")}, [{"text": "q", "at": ""}], "r")
    assert len(unknown) == 1 and unknown[0]["requests"] == [{"text": "q", "at": ""}] and len(unknown[0]["id"]) == 16
