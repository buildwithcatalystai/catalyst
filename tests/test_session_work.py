"""What the assistant DID in a turn travels with it: files changed, commands run, pull requests — read from the session's
own file (2026-12-21; user: "lets start syncing tool calls, because we will need code edits, repo names, PRs raised").

stdlib only:
    ~/.pyenv/versions/mcp-env/bin/python -m pytest tests/test_session_work.py
"""
import json
import os
import pathlib
import sys
import time

HOOKS = pathlib.Path(__file__).resolve().parent.parent / "hooks"
sys.path.insert(0, str(HOOKS))
import session_turns as ST  # noqa: E402
import session_work as SW  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"


def _line(entry):
    return json.dumps(entry, separators=(",", ":"))


def _repo(tmp_path, name="payouts-service", remote="git@github.com:acme/payouts-service.git", branch="fix/settlement-errors"):
    root = tmp_path / name
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "config").write_text(f'[core]\n\tbare = false\n[remote "origin"]\n\turl = {remote}\n')
    (root / ".git" / "HEAD").write_text(f"ref: refs/heads/{branch}\n")
    (root / "src" / "consumers").mkdir(parents=True)
    SW._repo_cache.clear()
    return root


def typed(uid, text, at):
    return {"type": "user", "uuid": uid, "timestamp": at, "sessionId": SID, "origin": {"kind": "human"},
            "message": {"role": "user", "content": [{"type": "text", "text": text}]}}


def said(text, at):
    return {"type": "assistant", "uuid": "a" + at, "timestamp": at, "sessionId": SID,
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def call(cid, name, args, at, cwd):
    return {"type": "assistant", "uuid": "t" + cid, "timestamp": at, "sessionId": SID, "cwd": cwd, "gitBranch": "main",
            "message": {"role": "assistant", "content": [{"type": "tool_use", "id": cid, "name": name, "input": args}]}}


def back(cid, text, at, failed=False):
    return {"type": "user", "uuid": "r" + cid, "timestamp": at, "sessionId": SID,
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": cid, "content": text, "is_error": failed}]}}


def stop(at):
    return {"type": "system", "subtype": "stop_hook_summary", "timestamp": at, "sessionId": SID}


def _write(path, entries):
    path.write_text("\n".join(_line(e) for e in entries) + "\n")
    old = time.time() - 3600
    os.utime(path, (old, old))
    return str(path)


def _session(tmp_path, root):
    cwd = str(root)
    f = str(root / "src" / "consumers" / "settlement.py")
    return _write(tmp_path / f"{SID}.jsonl", [
        typed("u1", "catch SettlementError only", "2026-12-21T09:00:01Z"),
        call("c1", "Read", {"file_path": str(root / "src" / "consumers" / "base.py")}, "2026-12-21T09:00:02Z", cwd),
        back("c1", "THE FILE'S OWN TEXT", "2026-12-21T09:00:03Z"),
        call("c2", "Edit", {"file_path": f, "old_string": "except Exception:", "new_string": "except SettlementError:"}, "2026-12-21T09:00:04Z", cwd),
        back("c2", "updated", "2026-12-21T09:00:05Z"),
        call("c3", "Edit", {"file_path": str(root / "src" / "other.py"), "old_string": "a", "new_string": "b"}, "2026-12-21T09:00:06Z", cwd),
        back("c3", "String to replace not found", "2026-12-21T09:00:07Z", failed=True),
        call("c4", "Bash", {"command": "pytest tests/consumers -q"}, "2026-12-21T09:00:08Z", cwd),
        back("c4", "12 passed AND A SECRET LINE", "2026-12-21T09:00:09Z"),
        call("c5", "Bash", {"command": 'git commit -q -m "Settlement consumer: catch SettlementError only" && gh pr create --fill'}, "2026-12-21T09:00:10Z", cwd),
        back("c5", "https://github.com/acme/payouts-service/pull/412\n", "2026-12-21T09:00:11Z"),
        call("c6", "Edit", {"file_path": str(root / ".env"), "old_string": "KEY=1", "new_string": "KEY=topsecret"}, "2026-12-21T09:00:12Z", cwd),
        back("c6", "updated", "2026-12-21T09:00:13Z"),
        said("Done, and the pull request is up.", "2026-12-21T09:00:14Z"),
        stop("2026-12-21T09:00:15Z"),
        typed("u2", "thanks", "2026-12-21T09:05:01Z"),
        said("Any time.", "2026-12-21T09:05:02Z"),
        stop("2026-12-21T09:05:03Z"),
    ])


def test_a_turns_work_is_read_from_the_file(tmp_path):
    root = _repo(tmp_path)
    turns = ST.claude_turns(_session(tmp_path, root))
    assert [t["reply"] for t in turns] == ["Done, and the pull request is up.", "Any time."]
    w = turns[0]["work"]
    assert "work" not in turns[1]                         # a turn that did nothing carries no work
    assert w["repos"] == [{"name": "acme/payouts-service", "host": "github.com", "folder": "payouts-service",
                           "branch": "fix/settlement-errors"}]
    edits = {e["path"]: e for e in w["edits"]}
    assert set(edits) == {"src/consumers/settlement.py", ".env"}          # the refused change never happened
    assert edits["src/consumers/settlement.py"]["diff"] == "- except Exception:\n+ except SettlementError:"
    assert "diff" not in edits[".env"]                    # a file that holds secrets: its lines stay on the laptop
    assert [r["path"] for r in w["reads"]] == ["src/consumers/base.py"]
    cmds = {c["cmd"][:10]: c for c in w["commands"]}
    assert "out" not in cmds["pytest tes"]                # what a command printed is kept only for git and gh
    assert w["prs"] == [{"repo": 0, "url": "https://github.com/acme/payouts-service/pull/412", "new": True}]
    assert w["commits"][0]["msg"] == "Settlement consumer: catch SettlementError only"
    sent = json.dumps(turns)
    assert "THE FILE'S OWN TEXT" not in sent and "A SECRET LINE" not in sent and "topsecret" not in sent


def test_the_turn_being_ended_now_carries_its_work(tmp_path):
    root = _repo(tmp_path)
    path = tmp_path / f"{SID}.jsonl"
    cwd = str(root)
    path.write_text("\n".join(_line(e) for e in [
        typed("u0", "earlier", "2026-12-21T08:00:01Z"), said("ok", "2026-12-21T08:00:02Z"), stop("2026-12-21T08:00:03Z"),
        typed("u1", "add the retry", "2026-12-21T09:00:01Z"),
        call("c1", "Write", {"file_path": str(root / "src" / "retry.py"), "content": "def retry():\n    pass\n"}, "2026-12-21T09:00:02Z", cwd),
        back("c1", "created", "2026-12-21T09:00:03Z"),
        said("Added.", "2026-12-21T09:00:04Z"),
    ]) + "\n")
    live = ST.claude_since_stop(str(path))
    assert [t["id"] for t in live] == ["u1"] and live[0]["open"]
    assert live[0]["work"]["edits"] == [{"repo": 0, "path": "src/retry.py", "op": "write", "added": 2, "removed": 0,
                                         "diff": "+ def retry():\n+     pass"}]


def test_a_remote_is_named_without_its_sign_in():
    assert SW.remote_name("git@github.com:acme/payouts-service.git") == ("github.com", "acme/payouts-service")
    assert SW.remote_name("https://pat:ghp_secret@gitlab.acme.io/team/sub/app.git") == ("gitlab.acme.io", "team/sub/app")
    assert SW.remote_name("ssh://git@bitbucket.org:7999/team/app") == ("bitbucket.org", "team/app")
    assert SW.remote_name("") == ("", "")


def test_a_home_folder_kept_in_git_is_no_repository(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".git").mkdir(parents=True)
    (home / "notes").mkdir()
    monkeypatch.setenv("HOME", str(home))
    SW._repo_cache.clear()
    assert SW.repo_of(str(home / "notes" / "plan.md")) is None
    assert SW.shown_path(str(home / "notes" / "plan.md"), None) == "~/notes/plan.md"


def test_a_codex_patch_and_command_are_work(tmp_path):
    root = _repo(tmp_path)
    patch = "*** Begin Patch\n*** Update File: src/consumers/settlement.py\n@@\n-except Exception:\n+except SettlementError:\n*** Add File: src/retry.py\n+def retry(): pass\n*** End Patch"
    rows = [
        {"timestamp": "2026-12-21T09:00:00Z", "type": "session_meta", "payload": {"id": "cx-1", "cwd": str(root), "source": "vscode",
                                                                               "git": {"branch": "fix/settlement-errors", "repository_url": "git@github.com:acme/payouts-service.git"}}},
        {"timestamp": "2026-12-21T09:00:01Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-1"}},
        {"timestamp": "2026-12-21T09:00:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": "catch SettlementError only"}},
        {"timestamp": "2026-12-21T09:00:03Z", "type": "response_item", "payload": {"type": "custom_tool_call", "name": "apply_patch", "call_id": "p1", "input": patch}},
        {"timestamp": "2026-12-21T09:00:04Z", "type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "p1", "output": "Success"}},
        {"timestamp": "2026-12-21T09:00:05Z", "type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "s1",
                                                                                  "arguments": json.dumps({"cmd": "gh pr create --fill", "workdir": str(root)})}},
        {"timestamp": "2026-12-21T09:00:06Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "s1",
                                                                                  "output": "Chunk ID: 1\nProcess exited with code 0\nOutput:\nhttps://github.com/acme/payouts-service/pull/413\n"}},
        {"timestamp": "2026-12-21T09:00:07Z", "type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "Done."}},
    ]
    path = tmp_path / "rollout-2026-12-21T09-00-00-cx-1.jsonl"
    path.write_text("\n".join(_line(r) for r in rows) + "\n")
    turns = ST.codex_turns(str(path))
    w = turns[0]["work"]
    assert turns[0]["id"] == "turn-1" and turns[0]["reply"] == "Done."
    assert w["repos"][0]["name"] == "acme/payouts-service"
    assert [(e["path"], e["op"]) for e in w["edits"]] == [("src/consumers/settlement.py", "edit"), ("src/retry.py", "add")]
    assert w["prs"] == [{"repo": 0, "url": "https://github.com/acme/payouts-service/pull/413", "new": True}]


def test_a_turns_work_stays_within_its_size(tmp_path):
    root = _repo(tmp_path)
    w = SW.Work()
    for i in range(80):
        w.call("Write", {"file_path": str(root / "src" / f"f{i}.py"), "content": "x = 1\n" * 400}, str(root), "", f"c{i}")
    done = w.done()
    assert len(done["edits"]) == SW.EDITS_MAX and done["more_edits"] == 20
    assert sum(len(e.get("diff", "")) for e in done["edits"]) <= SW.DIFFS_TOTAL + len(SW.CUT) * SW.EDITS_MAX
    assert all(len(e.get("diff", "")) <= SW.DIFF_CHARS + len(SW.CUT) for e in done["edits"])
