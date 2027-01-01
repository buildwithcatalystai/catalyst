"""The memory hook on every message (2026-12-25): what the UserPromptSubmit hook adds, and what it never repeats.

The server is a stand-in (``post``): the hook's own job is the exchange — a person not known to have it on is asked
about with no message text, the ids a session was shown ride with the next call, a compaction clears them, and any
failure leaves the one-line nudge. stdlib only:
    ~/.pyenv/versions/mcp-env/bin/python -m pytest tests/test_memory_nudge.py
"""
import io
import json
import pathlib
import sys

import pytest

HOOKS = pathlib.Path(__file__).resolve().parent.parent / "hooks"
sys.path.insert(0, str(HOOKS))
import memory_nudge as MN  # noqa: E402

SID = "aaaaaaaa-1111-2222-3333-444444444444"
DOOR = {"url": "https://catalyst.test/api/events/memory", "token": "t", "budget": 3.0}
BLOCK = "What Catalyst already holds for this message, under Order batching:\nFacts\n- [Fabc12345] 2026-12-20 · Open batching is live in two cities"


@pytest.fixture(autouse=True)
def _own_state(tmp_path, monkeypatch):
    monkeypatch.setattr(MN, "STATE", tmp_path / "nudge")
    signed = tmp_path / "jwt.json"
    signed.write_text("{}")
    monkeypatch.setattr(MN, "SIGNED_IN", signed)
    monkeypatch.setattr(MN, "_a_person", lambda event: True)
    monkeypatch.setattr(MN, "_app", lambda event: "claude_code")
    monkeypatch.setattr(MN, "_receipt_on", lambda: True)
    import statusline_capture as SC                      # the status line's record stays in the test's own folder
    monkeypatch.setattr(SC, "STATE_DIR", str(tmp_path / "statusline"))


class Server:
    """Answers like ``POST /api/events/memory`` and keeps every body it was sent."""

    def __init__(self, on=True, answers=None, reach=True):
        self.on, self.reach, self.bodies = on, reach, []
        self.answers = list(answers or [])

    def __call__(self, url, token, body, timeout):
        self.bodies.append(body)
        if not self.reach:
            return None
        if not self.on:
            return {"on": False}
        if body.get("probe"):
            return {"on": True, "block": "", "ids": []}
        return self.answers.pop(0) if self.answers else {"on": True, "kind": "none", "block": "", "ids": []}


def _run(prompt, server, event="UserPromptSubmit", monkeypatch=None):
    monkeypatch.setattr(MN, "_door", lambda: DOOR)
    monkeypatch.setattr(MN, "_post", server)
    out = io.StringIO()
    old = sys.stdout
    sys.stdout = out
    try:
        MN.main(io.StringIO(json.dumps({"hook_event_name": event, "session_id": SID, "prompt": prompt})))
    finally:
        sys.stdout = old
    text = out.getvalue()
    return json.loads(text)["hookSpecificOutput"]["additionalContext"] if text else ""


def test_a_person_with_it_off_is_only_asked_about_and_keeps_the_nudge(monkeypatch):
    server = Server(on=False)
    first = _run("why are the batching accepts dropping in Delhi", server, monkeypatch=monkeypatch)
    later = _run("and what changed in the allocation service", server, monkeypatch=monkeypatch)
    assert MN.NOTE in first and MN.LINE in later
    assert all(b.get("probe") and "message" not in b for b in server.bodies)      # their words never left the machine


def test_the_block_comes_and_what_was_shown_rides_with_the_next_call(monkeypatch):
    server = Server(answers=[{"on": True, "kind": "work", "topic": "Order batching", "block": BLOCK, "ids": ["Fabc12345", "E11112222"]},
                             {"on": True, "kind": "work", "topic": "Order batching", "block": "", "ids": []}])
    first = _run("why are the batching accepts dropping in Delhi", server, monkeypatch=monkeypatch)
    second = _run("show me the accept check query for it", server, monkeypatch=monkeypatch)
    assert BLOCK in first and MN.NOTE in first              # the first message keeps the fuller note with the tool names
    assert second == ""                                      # on, and nothing new to add: nothing is said
    sent = [b for b in server.bodies if "message" in b]
    assert sent[0]["seen"] == [] and sent[1]["seen"] == ["Fabc12345", "E11112222"]
    assert sent[1]["last_topic"] == "Order batching"
    assert sum(1 for b in server.bodies if b.get("probe")) == 1                   # asked about once, then known on


def test_a_compaction_clears_what_was_shown(monkeypatch):
    server = Server(answers=[{"on": True, "kind": "work", "topic": "Order batching", "block": BLOCK, "ids": ["Fabc12345"]},
                             {"on": True, "kind": "work", "topic": "Order batching", "block": BLOCK, "ids": ["Fabc12345"]}])
    _run("why are the batching accepts dropping in Delhi", server, monkeypatch=monkeypatch)
    _run("", server, event="PreCompact", monkeypatch=monkeypatch)
    again = _run("why are the batching accepts dropping in Delhi", server, monkeypatch=monkeypatch)
    sent = [b for b in server.bodies if "message" in b]
    assert sent[1]["seen"] == [] and BLOCK in again and MN.NOTE in again


def test_a_server_not_reached_in_time_leaves_the_nudge(monkeypatch):
    server = Server(reach=False)
    first = _run("why are the batching accepts dropping in Delhi", server, monkeypatch=monkeypatch)
    later = _run("and what changed in the allocation service", server, monkeypatch=monkeypatch)
    assert MN.NOTE in first and MN.LINE in later and "What Catalyst already holds" not in later


def test_a_paused_or_failed_answer_leaves_the_nudge(monkeypatch):
    server = Server(answers=[{"on": True, "block": "", "ids": [], "why": "paused"}])
    _run("first message of the session here", Server(answers=[{"on": True, "kind": "none", "block": "", "ids": []}]), monkeypatch=monkeypatch)
    later = _run("why are the batching accepts dropping in Delhi", server, monkeypatch=monkeypatch)
    assert MN.LINE in later


def test_a_scripted_session_is_never_sent(monkeypatch):
    monkeypatch.setattr(MN, "_a_person", lambda event: False)
    server = Server()
    out = _run("why are the batching accepts dropping in Delhi", server, monkeypatch=monkeypatch)
    assert server.bodies == [] and MN.NOTE in out


def test_short_messages_and_commands_are_left_alone(monkeypatch):
    server = Server()
    assert _run("yes", server, monkeypatch=monkeypatch) == ""
    assert _run("/catalyst:sync this tab", server, monkeypatch=monkeypatch) == ""
    assert server.bodies == []


def test_the_message_is_the_persons_own_words_never_the_editors_wrapper():
    """0.1.154: an opened-file note, a selection or a reminder around the message is taken out before anything is sent;
    pasted text stays, after their own words; a wrapper alone is nothing to ask."""
    note = "<ide_opened_file>The user opened the file /x/Gateway notes.md in the IDE. This may or may not be related.</ide_opened_file>"
    assert MN.own_words(note + " how is reachability going?") == "how is reachability going?"
    assert MN.own_words("<ide_selection>The user selected the lines 1 to 9:\nclass A:\n  pass\n</ide_selection>\nwhy does this fail") == "why does this fail"
    assert MN.own_words('see <pasted_content id="7">the accept rate fell</pasted_content id="7"> is it right') == "see is it right the accept rate fell"
    assert MN.own_words("fix it <ide_selection>900 lines, cut by a length limit") == "fix it"
    assert MN.own_words(note) == ""
    assert MN.TIMEOUT_S == 4.0


# ── what the person sees of it (0.1.155): the receipt line, the status line, /catalyst:brain ─────────────────────────

def _whole(prompt, server, monkeypatch):
    """The hook's whole answer, and the status line's record after it."""
    import statusline_capture as SC
    monkeypatch.setattr(MN, "_door", lambda: DOOR)
    monkeypatch.setattr(MN, "_post", server)
    out, old = io.StringIO(), sys.stdout
    sys.stdout = out
    try:
        MN.main(io.StringIO(json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": SID, "prompt": prompt})), argv=[])
    finally:
        sys.stdout = old
    try:
        record = json.loads(pathlib.Path(SC._path(SID)).read_text())
    except Exception:
        record = {}
    return (json.loads(out.getvalue()) if out.getvalue() else {}), record


HANDED = {"on": True, "kind": "work", "topic": "Order batching › Open batching rollout", "block": BLOCK,
          "ids": ["T1a2b3c4d", "Fabc12345", "F22223333", "E11112222"]}


def test_a_hand_over_is_said_to_the_person_in_one_line_and_counted_on_the_status_line(monkeypatch):
    out, record = _whole("why are the batching accepts dropping in Delhi", Server(answers=[dict(HANDED)]), monkeypatch)
    said = out["systemMessage"]
    assert "Company Brain: where it stands · 2 facts · 1 expertise · Order batching › Open batching rollout" in said
    assert BLOCK in out["hookSpecificOutput"]["additionalContext"]          # Claude still gets the block itself
    assert record["inflight"] is None                                         # the spinner stopped
    assert record["last_brain"]["label"].endswith("· Open batching rollout")  # the short name on the status line
    assert (record["brain_facts"], record["brain_expertise"]) == (2, 1)


def test_nothing_to_add_says_nothing_and_clears_the_last_result(monkeypatch):
    _whole("why are the batching accepts dropping in Delhi", Server(answers=[dict(HANDED)]), monkeypatch)
    out, record = _whole("and thanks, that is all for now on this", Server(answers=[{"on": True, "kind": "none", "block": "", "ids": []}]), monkeypatch)
    assert out == {} and record["last_brain"] is None
    assert (record["brain_facts"], record["brain_expertise"]) == (2, 1)       # the session's count stays


def test_a_slow_or_unavailable_brain_is_said_honestly(monkeypatch):
    _whole("first message of the session here", Server(answers=[{"on": True, "kind": "none", "block": "", "ids": []}]), monkeypatch)
    late, _ = _whole("why are the batching accepts dropping in Delhi", Server(reach=False), monkeypatch)
    assert "no answer in time" in late["systemMessage"] and MN.LINE in late["hookSpecificOutput"]["additionalContext"]
    off, _ = _whole("and what changed in the allocation service", Server(answers=[{"on": True, "block": "", "ids": [], "why": "paused"}]), monkeypatch)
    assert "not available just now" in off["systemMessage"]


def test_a_person_with_it_off_sees_no_receipt_and_no_status_record(monkeypatch):
    out, record = _whole("why are the batching accepts dropping in Delhi", Server(on=False), monkeypatch)
    assert "systemMessage" not in out and record == {}


def test_a_personal_task_is_said_as_one(monkeypatch):
    answer = {"on": True, "kind": "personal", "topic": "", "block": "This is about their own work: read whois me and waiting.", "ids": []}
    out, record = _whole("what is pending on me this week", Server(answers=[answer]), monkeypatch)
    assert "a personal task" in out["systemMessage"] and (record.get("brain_facts") or 0) == 0


def test_the_receipt_can_be_turned_off_on_a_machine(monkeypatch):
    monkeypatch.setattr(MN, "_receipt_on", lambda: False)
    out, record = _whole("why are the batching accepts dropping in Delhi", Server(answers=[dict(HANDED)]), monkeypatch)
    assert "systemMessage" not in out and BLOCK in out["hookSpecificOutput"]["additionalContext"]
    assert record["brain_facts"] == 2                                         # the status line still counts it


def test_the_command_prints_what_was_handed_in_full(monkeypatch, capsys):
    _whole("why are the batching accepts dropping in Delhi", Server(answers=[dict(HANDED)]), monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
    capsys.readouterr()
    MN.main(argv=["--last"])
    text = capsys.readouterr().out
    assert "why are the batching accepts dropping in Delhi" in text and "2 facts · 1 expertise" in text
    assert "Open batching is live in two cities" in text                      # the facts themselves, not only the count


def test_the_status_line_spins_while_it_checks_then_holds_the_result_then_counts_it():
    sys.path.insert(0, str(HOOKS.parent / "statusline"))
    import statusline as SL
    now = 1_800_000_000_000
    checking = {"version": 1, "inflight": {"label": "checking the Company Brain", "at": now, "ttl_s": 6, "by": "brain"}}
    assert "checking the Company Brain" in SL.strip_ansi(SL.render(checking, now + 1000))
    assert "checking" not in SL.strip_ansi(SL.render(checking, now + 7000))   # a check that never ended stops spinning
    after = {"version": 1, "inflight": None, "brain_facts": 10, "brain_expertise": 4,
             "last_brain": {"label": "Company Brain: 10 facts · 4 expertise · Open batching rollout", "at": now}}
    assert "Company Brain: 10 facts · 4 expertise · Open batching rollout" in SL.strip_ansi(SL.render(after, now + 3000))
    assert "10 facts and 4 expertise from the Company Brain" in SL.strip_ansi(SL.render(after, now + 30000))
