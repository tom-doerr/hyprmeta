"""Which Codex thread a terminal shows, read from Codex's own files. stdlib only.

* Codex TUIs are clients of one app-server daemon (codex-cli 0.16x on). The daemon,
  not the TUI, holds a thread's rollout open, so `/proc/<pid>/fd` names no thread for
  such a TUI (`newest_held_rollout` still serves a TUI that runs its threads itself).
* The terminal title does: `<thread name> | <dir>`, a braille spinner in front while a
  turn runs. `thread_name` is in ~/.codex/session_index.jsonl (a later line is a
  rename); each thread's cwd and rollout path are in ~/.codex/state_<N>.sqlite. Names
  repeat, so the dir must match too, and the most recently updated such thread wins.
* A turn always ends with `task_complete` or `turn_aborted` in the rollout. A daemon
  restart (it updates itself) makes every TUI reconnect, and their titles flicker
  spinner -> idle with no turn behind them. On Dec 2 2026 a 03:49 restart got 14
  windows marked finished whose threads had last ended a turn weeks earlier; the
  restart wrote nothing to their rollouts. `turn_ended_since` tells the two apart.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Iterable

BRAILLE = range(0x2801, 0x2900)  # Codex's title spinner (U+2800, blank, is no frame)
TURN_END_EVENTS = frozenset({"task_complete", "turn_aborted"})
STATE_DB = re.compile(r"^state_(\d+)\.sqlite$")


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def title_thread(title: str) -> tuple[str, str] | None:
    """(thread name, dir basename) from a Codex title `[spinner ]<name> | <dir>`."""
    t = title.strip()
    if t and ord(t[0]) in BRAILLE:
        t = t[1:].strip()
    name, sep, dirname = t.rpartition(" | ")
    name, dirname = name.strip(), dirname.strip()
    return (name, dirname) if sep and name and dirname else None


class CodexThreads:
    """Thread lookups by terminal title; the name index is re-read only when it changes."""

    def __init__(self, home: Path | None = None) -> None:
        self.home = home or codex_home()
        self._sig: tuple[int, int] | None = None
        self._by_name: dict[str, list[str]] = {}

    def state_db(self) -> Path | None:
        """The newest state_<N>.sqlite (Codex bumps N when its schema changes)."""
        found = [(int(m.group(1)), p) for p in self.home.glob("state_*.sqlite") if (m := STATE_DB.match(p.name))]
        return max(found)[1] if found else None

    def _names(self) -> dict[str, list[str]]:
        path = self.home / "session_index.jsonl"
        try:
            st = path.stat()
        except FileNotFoundError:
            return {}
        if (st.st_mtime_ns, st.st_size) != self._sig:
            names: dict[str, str] = {}
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue  # a line being appended right now
                    if isinstance(d, dict) and d.get("id") and d.get("thread_name"):
                        names[str(d["id"])] = str(d["thread_name"])
            by_name: dict[str, list[str]] = {}
            for tid, name in names.items():
                by_name.setdefault(name, []).append(tid)
            self._by_name, self._sig = by_name, (st.st_mtime_ns, st.st_size)
        return self._by_name

    def find(self, title: str) -> tuple[str, str] | None:
        """(thread id, rollout path) for a Codex terminal title; None when Codex's files
        name no such thread (no `<name> | <dir>` title, an unknown name, no state db).
        Raises OSError / sqlite3.Error when they cannot be read."""
        parsed = title_thread(title)
        if parsed is None:
            return None
        ids = self._names().get(parsed[0])
        db = self.state_db() if ids else None
        if db is None:
            return None
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
        try:
            rows = con.execute(f"select id, rollout_path, cwd, source from threads where id in "
                               f"({','.join('?' * len(ids))}) order by updated_at desc", ids).fetchall()
        finally:
            con.close()
        for tid, rollout, cwd, source in rows:
            if Path(str(cwd)).name == parsed[1] and "subagent" not in str(source or ""):
                return str(tid), str(rollout)
        return None


def turn_ended_since(rollout: str, since: float, tail_bytes: int = 256 * 1024) -> bool:
    """Does the rollout record a turn end (`task_complete` / `turn_aborted`) at or after
    `since` (epoch s)? Only the newest turn end counts; none in the tail = no."""
    with open(rollout, "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - tail_bytes))
        tail = f.read().decode(errors="replace")
    for line in reversed(tail.splitlines()):
        if '"event_msg"' not in line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue  # the tail's cut first line
        if isinstance(e, dict) and (e.get("payload") or {}).get("type") in TURN_END_EVENTS:
            return datetime.fromisoformat(str(e.get("timestamp"))).timestamp() >= since
    return False


def rollouts_held(pid: int) -> list[str]:
    """Rollout files a process holds open."""
    try:
        fds = os.listdir(f"/proc/{pid}/fd")
    except OSError:
        return []
    out = []
    for fd in fds:
        try:
            target = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            continue
        if "/.codex/sessions/" in target and target.endswith(".jsonl"):
            out.append(target)
    return out


def newest_held_rollout(pids: Iterable[int]) -> str | None:
    """The NEWEST rollout the processes hold open (a process also holds stale ones)."""
    best, best_mtime = None, -1.0
    for pid in pids:
        for path in rollouts_held(pid):
            try:
                mtime = os.stat(path).st_mtime
            except OSError:
                continue
            if mtime > best_mtime:
                best, best_mtime = path, mtime
    return best
