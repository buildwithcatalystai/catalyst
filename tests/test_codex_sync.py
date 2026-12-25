"""The same hooks run in Claude Code and in Codex, and every synced message says which session it came from.

Before 2026-12-19 nothing synced from Codex: it spells our server ``mcp__catalyst_mcp__`` (underscore), the hooks
looked for ``catalyst-mcp__``, so no tab was ever bound. The events below are the shapes Codex 0.148 really sends.

Runs the REAL hook scripts as subprocesses against a throwaway $HOME and a local HTTP server. stdlib only:
    ~/.pyenv/versions/mcp-env/bin/python -m pytest tests/test_codex_sync.py
"""
import base64
import http.server
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import threading

import pytest

HOOKS = pathlib.Path(__file__).resolve().parent.parent / "hooks"
sys.path.insert(0, str(HOOKS))
import client_info  # noqa: E402

ENTRY = {"mode": "deep_analysis", "session_id": "M1", "app_root": "/p", "gen_stream_id": "g",
         "events_jwt": "j", "events_jwt_exp": "2030-01-01T00:00:00+00:00"}


def _usage(total, inp, cached, out):
    last = {"input_tokens": inp, "cached_input_tokens": cached, "cache_write_input_tokens": 0, "output_tokens": out}
    return {"type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": {"total_tokens": total}, "last_token_usage": last}}}


def _said(text):
    return {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                                 "content": [{"type": "output_text", "text": text}]}}


@pytest.fixture
def lab(tmp_path):
    """A home folder, a server that keeps what is posted, and a way to fire a hook."""
    posted = []

    class Server(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            posted.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "CODEX_HOME": str(tmp_path / ".codex"),
           "CATALYST_BACKEND_URL": f"http://127.0.0.1:{server.server_port}"}

    def fire(script, **event):
        run = subprocess.run([sys.executable, str(HOOKS / script)], input=json.dumps(event),
                             capture_output=True, text=True, env=env)
        return json.loads(run.stdout) if run.stdout.strip() else {}

    yield tmp_path, fire, posted
    server.shutdown()


def _codex_home(home, session, name):
    folder = home / ".codex"
    folder.mkdir()
    part = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).decode().rstrip("=")  # noqa: E731
    claims = {"email": "pat@example.com", "https://api.openai.com/auth": {"chatgpt_user_id": "user-9"}}
    (folder / "auth.json").write_text(json.dumps({"tokens": {"id_token": f"{part({})}.{part(claims)}.s",
                                                             "access_token": "SECRET", "refresh_token": "SECRET"}}))
    db = sqlite3.connect(folder / "state_5.sqlite")
    db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT NOT NULL, name TEXT)")
    db.execute("INSERT INTO threads VALUES (?, 'open catalyst', ?)", (session, name))
    db.commit()
    db.close()


def test_a_codex_session_binds_and_syncs_with_its_name_and_login(lab):
    home, fire, posted = lab
    _codex_home(home, "cx-1", "Weekly order check")
    rollout = home / "rollout-2026-12-19-cx-1.jsonl"
    rollout.write_text(json.dumps({"type": "turn_context", "payload": {"model": "gpt-x"}}) + "\n")
    base = {"session_id": "cx-1", "turn_id": "t1", "transcript_path": str(rollout)}
    tool = "mcp__catalyst_mcp__"

    fire("catalyst-block-native.py", **base, hook_event_name="PreToolUse", tool_name=tool + "ensure_auth", tool_input={"home": True})
    fire("hook_record.py", **base, hook_event_name="PostToolUse", tool_name=tool + "ensure_auth", tool_input={},
         tool_response={"content": [{"type": "text", "text": json.dumps(ENTRY)}], "isError": False})
    stamped = fire("catalyst-block-native.py", **base, hook_event_name="PreToolUse",
                   tool_name=tool + "coding_workspace__read", tool_input={"path": "a"})
    assert stamped["hookSpecificOutput"]["updatedInput"] == {"path": "a", "session_id": "M1"}

    with rollout.open("a") as fh:
        for line in (_said("Reading it."), _usage(130, 120, 100, 10), _usage(130, 120, 100, 10)):
            fh.write(json.dumps(line) + "\n")
    fire("hook_record.py", **base, hook_event_name="Stop", last_assistant_message="Reading it.")
    fire("hook_record.py", **base, hook_event_name="Stop", last_assistant_message="Reading it.")

    assert [(p, b["kind"]) for p, b in posted] == [("/api/events/record/M1", "assistant_text"), ("/api/events/record/M1", "turn_cost")]
    assert posted[1][1]["payload"] == {"turn": 0, "input_tokens": 20, "output_tokens": 10, "cache_read_tokens": 100,
                                       "cache_creation_tokens": 0, "model": "gpt-x"}
    for _, body in posted:
        assert body["client"] == {"client": "codex", "session_id": "cx-1", "session_name": "Weekly order check",
                                  "account_email": "pat@example.com", "account_id": "user-9"}
        assert "SECRET" not in json.dumps(body)


def test_a_claude_code_tab_sends_its_live_name_and_login(lab):
    home, fire, posted = lab
    (home / ".claude" / "sessions").mkdir(parents=True)
    (home / ".claude" / "sessions" / "77.json").write_text(json.dumps({"sessionId": "cc-1", "name": "Renamed tab"}))
    (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "sam@example.com", "accountUuid": "u-1"}}))
    transcript = home / "cc-1.jsonl"
    transcript.write_text(json.dumps({"type": "ai-title", "aiTitle": "First title"}) + "\n")
    base = {"session_id": "cc-1", "transcript_path": str(transcript)}
    tool = "mcp__plugin_catalyst_catalyst-mcp__ensure_auth"
    fire("catalyst-block-native.py", **base, hook_event_name="PreToolUse", tool_name=tool, tool_input={"home": True})
    fire("hook_record.py", **base, hook_event_name="PostToolUse", tool_name=tool, tool_input={},
         tool_response=[{"type": "text", "text": json.dumps(ENTRY)}])
    fire("hook_record.py", **base, hook_event_name="UserPromptSubmit", prompt="hello")
    assert [b["client"] for _, b in posted] == [{"client": "claude_code", "session_id": "cc-1", "session_name": "Renamed tab",
                                                 "account_email": "sam@example.com", "account_id": "u-1"}]


def test_a_missing_name_or_login_is_empty_never_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "none"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    for event in ({"session_id": "x"}, {"session_id": "x", "turn_id": "t", "transcript_path": None}):
        got = client_info.info(event)
        assert (got["session_name"], got["account_email"], got["account_id"]) == ("", "", "")


def test_a_name_a_person_gave_wins_over_the_one_made_for_them(tmp_path):
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("\n".join(json.dumps(e) for e in (
        {"type": "custom-title", "customTitle": "Mine"}, {"type": "ai-title", "aiTitle": "Made"})))
    assert client_info._claude_title(str(transcript)) == "Mine"


def test_codex_installs_no_status_line(tmp_path):
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "PLUGIN_ROOT": "/p", "CLAUDE_PLUGIN_ROOT": "/p"}
    subprocess.run(["sh", str(HOOKS / "statusline_hook.sh"), "install"], input="{}", text=True, env=env, check=True)
    assert not (tmp_path / ".claude").exists() and not (tmp_path / ".catalyst-claude").exists()


# ── A tab with no Mindspace: one post per finished turn (2026-12-19) ─────────

def _signed_in(home, issued="2026-12-19T00:00:00+00:00", exp="2030-01-01T00:00:00+00:00"):
    state = home / ".claude" / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "catalyst-events-jwt.json").write_text(json.dumps({"events_jwt": "j", "exp": exp, "issued_at": issued}))
    return state


def _claude_turn(path):
    said = lambda *blocks: {"type": "assistant", "message": {"role": "assistant", "content": list(blocks)}}  # noqa: E731
    lines = [{"type": "user", "message": {"role": "user", "content": "fix the deploy script"}},
             said({"type": "text", "text": "Let me look."}),
             said({"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "cat deploy.sh"}}),
             {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "TOOL OUTPUT"}]}},
             said({"type": "thinking", "thinking": "PRIVATE THOUGHT"}),
             said({"type": "text", "text": "Fixed: it waits for the health check."})]
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")


def test_a_tab_with_no_mindspace_sends_the_request_and_the_closing_reply_and_nothing_else(lab):
    home, fire, posted = lab
    _signed_in(home)
    transcript = home / "s1.jsonl"
    _claude_turn(transcript)
    base = {"session_id": "s1", "transcript_path": str(transcript), "cwd": "/Users/pat/work/deployer"}

    assert fire("hook_record.py", **base, hook_event_name="UserPromptSubmit", prompt="fix the deploy script") == {}
    fire("hook_record.py", **base, hook_event_name="PostToolUse", tool_name="Bash", tool_input={"command": "cat deploy.sh"},
         tool_response="TOOL OUTPUT")
    assert posted == []                                         # nothing leaves before the agent stops
    fire("hook_record.py", **base, hook_event_name="Stop")

    assert [p for p, _ in posted] == ["/api/events/session"]
    body = posted[0][1]
    assert [r["text"] for r in body["turn"]["requests"]] == ["fix the deploy script"]
    assert body["turn"]["reply"] == "Fixed: it waits for the health check."
    assert body["client"]["folder"] == "deployer" and body["client"]["attended"] is True and body["renew"] is False
    sent = json.dumps(body)
    assert "TOOL OUTPUT" not in sent and "PRIVATE THOUGHT" not in sent and "Let me look." not in sent
    assert "/Users/pat" not in sent                             # the folder's name only, never the path
    assert not list((home / ".claude" / "state" / "catalyst-session-turns").glob("*.json"))


def test_a_script_started_session_is_never_sent(lab):
    home, fire, posted = lab
    _signed_in(home)
    live = home / ".claude" / "sessions"
    live.mkdir(parents=True)
    (live / "1.json").write_text(json.dumps({"sessionId": "s2", "kind": "headless"}))
    base = {"session_id": "s2", "transcript_path": str(home / "none.jsonl")}
    fire("hook_record.py", **base, hook_event_name="UserPromptSubmit", prompt="run the nightly")
    fire("hook_record.py", **base, hook_event_name="Stop", last_assistant_message="Done.")
    assert posted == []
    rollout = home / "rollout-x.jsonl"
    rollout.write_text(json.dumps({"type": "session_meta", "payload": {"originator": "codex_exec", "source": "exec"}}) + "\n")
    assert client_info.attended({"turn_id": "t", "transcript_path": str(rollout)}) is False
    rollout.write_text(json.dumps({"type": "session_meta", "payload": {"originator": "Codex Desktop", "source": "vscode"}}) + "\n")
    assert client_info.attended({"turn_id": "t", "transcript_path": str(rollout)}) is True


def test_a_session_with_no_tab_record_beside_tabs_that_have_one_is_a_scripts(lab, monkeypatch):
    """Found 2026-12-21: two ``claude -p --no-session-persistence`` test calls, their environment stripped, were synced
    as a person's coding sessions. Claude Code keeps a record per open tab and a file per session; a session with
    neither, where other tabs have a record, was started by a script. Where no tab has a record at all nothing can be
    told, and a session that keeps its own file is a tab someone can come back to: both read as a person's."""
    home, _fire, _posted = lab
    for name in ("CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_ENTRYPOINT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    assert client_info.attended({"session_id": "lonely"}) is True            # no records on this machine at all
    live = home / ".claude" / "sessions"
    live.mkdir(parents=True, exist_ok=True)
    (live / "7.json").write_text(json.dumps({"sessionId": "a-tab", "kind": "interactive"}))
    assert client_info.attended({"session_id": "a-tab"}) is True
    assert client_info.attended({"session_id": "lonely"}) is False
    assert client_info.attended({"session_id": "lonely", "transcript_path": str(home / "gone.jsonl")}) is False
    kept = home / "kept.jsonl"
    kept.write_text("{}\n")
    assert client_info.attended({"session_id": "lonely", "transcript_path": str(kept)}) is True
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ATTENDED", "1")                   # Claude Code's own word still wins
    assert client_info.attended({"session_id": "lonely"}) is True


def test_without_a_catalyst_sign_in_or_with_an_ended_one_nothing_is_held_or_sent(lab):
    home, fire, posted = lab
    base = {"session_id": "s3", "transcript_path": str(home / "none.jsonl")}
    fire("hook_record.py", **base, hook_event_name="UserPromptSubmit", prompt="hello")
    state = _signed_in(home, exp="2020-01-01T00:00:00+00:00")
    fire("hook_record.py", **base, hook_event_name="UserPromptSubmit", prompt="hello")
    fire("hook_record.py", **base, hook_event_name="Stop", last_assistant_message="Hi.")
    assert posted == [] and not (state / "catalyst-session-turns").exists()


def test_off_from_the_server_keeps_the_hook_quiet_and_an_old_sign_in_is_renewed(tmp_path):
    """The server's answer drives two things: ``sync: off`` silences the hook, ``events_jwt`` replaces the token."""
    answers = [{"ok": True, "kept": 2, "events_jwt": "fresh", "events_jwt_exp": "2031-01-01T00:00:00+00:00"},
               {"ok": True, "sync": "off", "retry_after_s": 21600}]
    posted = []

    class Server(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            posted.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            data = json.dumps(answers[min(len(posted), len(answers)) - 1]).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "CATALYST_BACKEND_URL": f"http://127.0.0.1:{server.server_port}"}
    state = _signed_in(tmp_path, issued="2026-11-01T00:00:00+00:00")

    def turn(n):
        for event in ({"hook_event_name": "UserPromptSubmit", "prompt": f"ask {n}"},
                      {"hook_event_name": "Stop", "last_assistant_message": f"answer {n}"}):
            subprocess.run([sys.executable, str(HOOKS / "hook_record.py")], capture_output=True, text=True, env=env,
                           input=json.dumps({"session_id": "s4", "transcript_path": str(tmp_path / "none.jsonl"), **event}))

    turn(1)
    assert posted[0]["renew"] is True
    assert json.loads((state / "catalyst-events-jwt.json").read_text())["events_jwt"] == "fresh"
    turn(2)                                                     # answered "off"
    turn(3)                                                     # so this one never leaves
    server.shutdown()
    assert len(posted) == 2 and posted[1]["renew"] is False
    assert not list((state / "catalyst-session-turns").glob("*.json"))


def test_a_tabs_folder_is_where_it_started_not_where_the_shell_stands(tmp_path):
    """A `cd` mid-session must not move the tab: the folder is read from the session's own file."""
    path = tmp_path / "s9.jsonl"
    path.write_text(json.dumps({"type": "user", "cwd": "/Users/me/work/deployer", "entrypoint": "cli", "sessionId": "s9",
                                "message": {"role": "user", "content": "hi"}}) + "\n")
    here = {"session_id": "s9", "transcript_path": str(path), "cwd": "/Users/me/.claude/skills"}
    assert client_info.session_info(here)["folder"] == "deployer"
    assert client_info.session_info({"session_id": "s9", "transcript_path": str(tmp_path / "none.jsonl"), "cwd": "/a/b/fallback"})["folder"] == "fallback"


def test_a_tab_its_person_paused_stays_on_the_laptop(tmp_path):
    """The door answers ``skip`` for a tab paused in Catalyst (or whose folder is kept out): that tab then sends and
    holds nothing until the marker ends; another tab is not touched."""
    posted = []

    class Server(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            posted.append(body)
            paused = body["client"]["session_id"] == "paused-tab"
            data = json.dumps({"ok": True, "kept": 0, "skip": "blocked", "retry_after_s": 600} if paused else {"ok": True, "kept": 2}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "CATALYST_BACKEND_URL": f"http://127.0.0.1:{server.server_port}"}
    state = _signed_in(tmp_path)

    def turn(tab, n):
        for event in ({"hook_event_name": "UserPromptSubmit", "prompt": f"ask {n}"},
                      {"hook_event_name": "Stop", "last_assistant_message": f"answer {n}"}):
            subprocess.run([sys.executable, str(HOOKS / "hook_record.py")], capture_output=True, text=True, env=env,
                           input=json.dumps({"session_id": tab, "transcript_path": str(tmp_path / "none.jsonl"), **event}))

    turn("paused-tab", 1)                                       # answered "skip"
    turn("paused-tab", 2)                                       # so this one never leaves, and its request is not held
    turn("other-tab", 3)
    server.shutdown()
    assert [b["client"]["session_id"] for b in posted] == ["paused-tab", "other-tab"]
    assert "paused-tab" in json.loads((state / "catalyst-session-paused.json").read_text())
    assert not list((state / "catalyst-session-turns").glob("*.json"))


def test_the_closing_reply_is_read_from_the_end_of_either_transcript(tmp_path):
    claude = tmp_path / "c.jsonl"
    _claude_turn(claude)
    assert client_info.closing_reply({"transcript_path": str(claude)}) == "Fixed: it waits for the health check."
    codex = tmp_path / "rollout-1.jsonl"
    codex.write_text("\n".join(json.dumps(line) for line in (
        _said("Looking."), {"type": "response_item", "payload": {"type": "function_call", "name": "shell"}},
        {"type": "response_item", "payload": {"type": "reasoning", "summary": [{"text": "hm"}]}}, _said("All done."))) + "\n")
    assert client_info.closing_reply({"transcript_path": str(codex), "turn_id": "t"}) == "All done."
    assert client_info.closing_reply({"last_assistant_message": " From the event. "}) == "From the event."
