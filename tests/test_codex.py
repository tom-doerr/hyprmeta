import json
import sqlite3

import pytest

from hyprmeta import codex


@pytest.mark.parametrize(
    "title,want",
    [
        ("Fix the scanner | proj", ("Fix the scanner", "proj")),
        ("⠧ Fix the scanner | proj", ("Fix the scanner", "proj")),  # spinner while a turn runs
        ("A | B | proj", ("A | B", "proj")),  # the dir is the LAST part
        ("⠀ blank braille | proj", ("⠀ blank braille", "proj")),  # U+2800 is no spinner frame
        ("btop", None),
        (" | proj", None),
        ("", None),
    ],
)
def test_title_thread(title, want):
    assert codex.title_thread(title) == want


def make_db(path, rows):
    con = sqlite3.connect(path)
    con.execute("create table threads (id text, rollout_path text, cwd text, source text, updated_at int)")
    con.executemany("insert into threads values (?, ?, ?, ?, ?)", rows)
    con.commit()
    con.close()


@pytest.fixture
def home(tmp_path):
    index = [
        {"id": "t-old", "thread_name": "Fix it"},
        {"id": "t-new", "thread_name": "Fix it"},
        {"id": "t-elsewhere", "thread_name": "Fix it"},
        {"id": "t-sub", "thread_name": "Fix it"},
        {"id": "t-ren", "thread_name": "Draft"},
        {"id": "t-ren", "thread_name": "Renamed"},  # a later line is a rename
    ]
    (tmp_path / "session_index.jsonl").write_text("\n".join(map(json.dumps, index)) + "\n{half a line")
    make_db(tmp_path / "state_4.sqlite", [("t-new", "/stale", "/h/proj", "cli", 9)])  # an older schema
    make_db(tmp_path / "state_5.sqlite", [
        ("t-old", "/r/old.jsonl", "/h/proj", "cli", 100),
        ("t-new", "/r/new.jsonl", "/h/proj", "cli", 200),
        ("t-elsewhere", "/r/else.jsonl", "/h/other", "cli", 300),
        ("t-sub", "/r/sub.jsonl", "/h/proj", '{"subagent": {}}', 400),
        ("t-ren", "/r/ren.jsonl", "/h/proj", "cli", 50),
    ])
    return tmp_path


def test_find_names_the_newest_thread_of_that_name_in_that_dir(home):
    threads = codex.CodexThreads(home)
    assert threads.state_db() == home / "state_5.sqlite"
    assert threads.find("⠋ Fix it | proj") == ("t-new", "/r/new.jsonl")  # not the sub-agent, not /h/other
    assert threads.find("Fix it | other") == ("t-elsewhere", "/r/else.jsonl")
    assert threads.find("Renamed | proj") == ("t-ren", "/r/ren.jsonl")
    assert threads.find("Draft | proj") is None
    assert threads.find("Fix it | nowhere") is None
    assert threads.find("[ ! ] Action Required | proj") is None
    assert threads.find("zsh") is None


def test_find_rereads_a_changed_index_and_needs_a_state_db(home):
    threads = codex.CodexThreads(home)
    assert threads.find("Later | proj") is None
    with open(home / "session_index.jsonl", "a") as f:
        f.write('\n{"id": "t-old", "thread_name": "Later"}\n')
    assert threads.find("Later | proj") == ("t-old", "/r/old.jsonl")
    for db in home.glob("state_*.sqlite"):
        db.unlink()
    assert threads.find("Later | proj") is None
    assert codex.CodexThreads(home / "absent").find("Fix it | proj") is None


def event(kind, ts):
    return json.dumps({"timestamp": ts, "type": "event_msg", "payload": {"type": kind}})


def test_turn_ended_since(tmp_path):
    rollout = tmp_path / "rollout.jsonl"
    lines = [event("task_started", "2026-12-02T02:40:00.000Z"), event("task_complete", "2026-12-02T02:41:00.500Z"),
             json.dumps({"timestamp": "2026-12-02T02:42:00Z", "type": "response_item", "payload": {}})]
    rollout.write_text("\n".join(lines) + "\n")
    end = 1796179260.5  # 2026-12-02T02:41:00.5Z
    assert codex.turn_ended_since(str(rollout), end - 1)
    assert codex.turn_ended_since(str(rollout), end)
    assert not codex.turn_ended_since(str(rollout), end + 1)  # e.g. a restart flicker an hour later
    rollout.write_text(event("task_started", "2026-12-02T02:40:00Z") + "\n")
    assert not codex.turn_ended_since(str(rollout), 0)  # running, never ended
    rollout.write_text("x" * 300 + "\n" + event("turn_aborted", "2026-12-02T02:41:00.5Z") + "\n")
    assert codex.turn_ended_since(str(rollout), end, tail_bytes=120)  # cut first line skipped; abort = end
    with pytest.raises(OSError):
        codex.turn_ended_since(str(tmp_path / "gone.jsonl"), 0)
