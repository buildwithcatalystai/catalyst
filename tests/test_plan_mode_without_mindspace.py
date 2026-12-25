"""Plan mode in a tab that only read memory (2026-12-25).

The plugin refuses Claude Code's plan mode while a tab has a Catalyst Mindspace open (the Wingman plans in the PRD). Since
memory is read from every coding tab, a tab that only READ memory has a row with no Mindspace — refusing plan mode there
took it away from every engineer (met the same day: a plan could not be shown for approval). Such a tab keeps plan mode.
Runs the REAL hook as a subprocess against a throwaway $HOME. stdlib only.
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile

HOOKS = pathlib.Path(__file__).resolve().parent.parent / "hooks"
CC = "tab-plan-mode-test"
SID = "MINDSPACE-20b4c1aa"

_home = tempfile.mkdtemp()
_env = {**os.environ, "HOME": _home}
(pathlib.Path(_home) / ".claude" / "state").mkdir(parents=True)


def cat(tool):
    return f"mcp__plugin_catalyst_catalyst-mcp__{tool}"


def pre(tool_name, tool_input=None):
    event = {"session_id": CC, "tool_name": tool_name, "tool_input": tool_input or {}}
    r = subprocess.run([sys.executable, str(HOOKS / "catalyst-block-native.py")],
                       input=json.dumps(event), capture_output=True, text=True, env=_env)
    try:
        out = json.loads(r.stdout or "{}")
        if (out.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny":
            return "deny"
    except Exception:
        pass
    return "deny" if r.returncode == 2 else "allow"


def post(tool, response):
    event = {"session_id": CC, "hook_event_name": "PostToolUse", "tool_name": cat(tool), "tool_input": {},
             "tool_response": [{"type": "text", "text": json.dumps(response)}]}
    subprocess.run([sys.executable, str(HOOKS / "hook_record.py")],
                   input=json.dumps(event), capture_output=True, text=True, env=_env)


def test_a_tab_that_only_read_memory_keeps_plan_mode():
    assert pre("ExitPlanMode") == "allow"                               # no Catalyst in the tab at all
    pre(cat("coding_workspace__recall"), {"query": "open batching"})    # a memory read claims the tab's row, no Mindspace
    assert pre("EnterPlanMode") == "allow"
    assert pre("ExitPlanMode") == "allow"


def test_a_tab_with_a_mindspace_open_still_has_no_plan_mode():
    pre(cat("health_check"))
    post("start_spec", {"session_id": SID, "app_root": "/p/x", "gen_stream_id": "g:1:1", "mode": "spec"})
    assert pre("ExitPlanMode") == "deny"
    assert pre("EnterPlanMode") == "deny"
    pre(cat("end"))                                                     # the row goes: plan mode is the tab's own again
    assert pre("ExitPlanMode") == "allow"
