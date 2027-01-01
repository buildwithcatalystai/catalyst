"""Catalyst's tools under the name the Claude desktop app gives them (2026-12-30).

The desktop app names every remote server by an id, so Catalyst's tools arrive as ``mcp__<id>__ensure_auth`` and
``mcp__<id>__coding_workspace__recall``. The hooks knew a Catalyst tool only by ``catalyst-mcp__`` in its name, so on a
computer that only ever used the desktop app the sign-in the hooks need was never kept (no coding session ever
reached Catalyst: two people, hundreds of tool calls, no line) and a tab was never tied to its Mindspace.
Runs the REAL hooks as subprocesses against a throwaway $HOME. stdlib only.
"""
import importlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile

HOOKS = pathlib.Path(__file__).resolve().parent.parent / "hooks"
SERVER = "98c614ab-a48a-4357-9ca0-9980f49cb7a9"
OTHER = "4edc5831-abd9-4c51-b02e-791afcaa393a"


def desk(tool, server=SERVER):
    return f"mcp__{server}__{tool}"


def _home():
    home = tempfile.mkdtemp()
    (pathlib.Path(home) / ".claude" / "state").mkdir(parents=True)
    return home


def _run(script, event, home):
    return subprocess.run([sys.executable, str(HOOKS / script)], input=json.dumps(event), capture_output=True,
                          text=True, env={**os.environ, "HOME": home})


def _state(home, name):
    p = pathlib.Path(home) / ".claude" / "state" / name
    return json.loads(p.read_text()) if p.exists() else None


def _client_info(home, monkeypatch):
    monkeypatch.setenv("HOME", home)
    sys.path.insert(0, str(HOOKS))
    import client_info
    return importlib.reload(client_info)


def test_a_catalyst_tool_is_known_under_the_desktop_apps_name(monkeypatch):
    ci = _client_info(_home(), monkeypatch)
    assert ci.tool_name(desk("coding_workspace__recall")) == "mcp__catalyst-mcp__coding_workspace__recall"
    assert ci.tool_name(desk("ensure_auth")) == "mcp__catalyst-mcp__ensure_auth"
    # the names every other app uses are left as they were
    assert ci.tool_name("mcp__plugin_catalyst_catalyst-mcp__end") == "mcp__plugin_catalyst_catalyst-mcp__end"
    assert ci.tool_name("mcp__catalyst_mcp__end") == "mcp__catalyst-mcp__end"
    assert ci.tool_name("Bash") == "Bash"


def test_a_plain_name_is_ours_only_once_its_server_is_known(monkeypatch):
    ci = _client_info(_home(), monkeypatch)
    assert ci.tool_name(desk("end")) == desk("end")                      # nothing says this server is Catalyst yet
    ci.tool_name(desk("open_scratchpad"))
    assert ci.tool_name(desk("end")) == "mcp__catalyst-mcp__end"
    assert ci.tool_name(desk("logout")) == "mcp__catalyst-mcp__logout"


def test_another_servers_tools_are_never_taken_for_catalysts(monkeypatch):
    ci = _client_info(_home(), monkeypatch)
    ci.tool_name(desk("coding_workspace__recall"))
    for tool in ("end", "logout", "recall", "search_meetings"):
        assert ci.tool_name(desk(tool, OTHER)) == desk(tool, OTHER)
    # the Company Brain connector has none of the plugin's own tools: it stays what it is
    assert ci.tool_name("mcp__claude_ai_Buildwithcatalyst_MCP__recall") == "mcp__claude_ai_Buildwithcatalyst_MCP__recall"


def test_the_sign_in_is_kept_when_it_comes_through_the_desktop_app():
    home = _home()
    event = {"session_id": "tab-desktop", "hook_event_name": "PostToolUse", "tool_name": desk("ensure_auth"),
             "tool_input": {}, "tool_response": [{"type": "text", "text": json.dumps(
                 {"ok": True, "events_jwt": "aaa.bbb.ccc", "events_jwt_exp": "2027-01-30T00:00:00Z"})}]}
    # as the app does it: the hook before the call gives the tab its row, the hook after it keeps the sign-in
    _run("catalyst-block-native.py", {**event, "hook_event_name": "PreToolUse", "tool_response": None}, home)
    _run("hook_record.py", event, home)
    kept = _state(home, "catalyst-events-jwt.json")
    assert kept and kept.get("events_jwt") == "aaa.bbb.ccc"


def test_a_desktop_tab_gets_its_own_row_on_its_first_catalyst_tool():
    home = _home()
    event = {"session_id": "tab-desktop", "hook_event_name": "PreToolUse",
             "tool_name": desk("coding_workspace__recall"), "tool_input": {"query": "x"}}
    _run("catalyst-block-native.py", event, home)
    reg = _state(home, "catalyst-active-session.json") or {}
    assert [r.get("claude_session_id") for r in reg.get("sessions") or []] == ["tab-desktop"]


def test_a_tool_of_another_server_claims_nothing():
    home = _home()
    event = {"session_id": "tab-desktop", "hook_event_name": "PreToolUse",
             "tool_name": desk("search_meetings", OTHER), "tool_input": {}}
    _run("catalyst-block-native.py", event, home)
    assert not (_state(home, "catalyst-active-session.json") or {}).get("sessions")
