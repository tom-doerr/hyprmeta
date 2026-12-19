"""How long since each window was used: the border of a forgotten one changes colour.

A window is "used" while it holds keyboard focus for `DWELL_S` (with follow_mouse
the cursor focuses every window it crosses, which is not use) or while its content
KEEPS changing: changes at most `GAP_S` apart that go on for `SUSTAIN_S`. A lone
change is not use: a resize, a workspace switch or a restarted Codex daemon redraws
idle terminals once.

How a content change is seen:
  - terminals: the mtime of their pty, which the kernel moves whenever a program
    writes to it (8 s steps). Works on hidden workspaces and costs one stat().
  - every other window: title changes (an event), and, while it is visible, a hash
    of its pixels. A hidden window that is no terminal shows only its title.

The age becomes a tag `stale-1` .. `stale-<LEVELS>`; window rules paint them.
`UsageTracker` is pure (no I/O); `sample` does the I/O and runs on a worker thread.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from statistics import median
from typing import Iterable

from .layout import TERMINALS, children_map

LEVELS = 8  # one pair of window rules per level (README "Window borders")
DWELL_S = 5.0
GAP_S = 600.0
SUSTAIN_S = 45.0  # below the sampling interval, so two changed samples in a row count
SAMPLE_INTERVAL_S = 60
NEIGHBOURS = 5
INSET = 10  # px (logical) cut off each side of a capture: border, rounded corners
CAPTURE_TIMEOUT_S = 10

STALE_TAGS = tuple(f"stale-{i}" for i in range(1, LEVELS + 1))


def usage_file() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or os.environ.get("TMPDIR") or "/tmp"
    return Path(runtime) / "hyprmeta" / "usage.json"


def stale_level(age_s: float, start_s: float, full_s: float) -> int:
    """0 below `start_s`, then 1..LEVELS on a log scale, the last one from `full_s` on."""
    if start_s <= 0 or age_s < start_s:
        return 0
    if age_s >= full_s:
        return LEVELS
    return 1 + int((LEVELS - 1) * math.log(age_s / start_s) / math.log(full_s / start_s))


@dataclass
class Usage:
    pid: int
    last_used: float
    burst_start: float = 0.0
    burst_last: float = 0.0
    pty_mtime: float = 0.0


@dataclass
class Sample:
    """What one window's pty or pixels say now (None = not looked at)."""

    pty_mtime: float | None = None
    pty_atime: float | None = None  # last input read: about when you last typed there
    pixels: str | None = None


class UsageTracker:
    def __init__(self, start_s: float, full_s: float, known: dict | None = None) -> None:
        self.start_s = start_s
        self.full_s = full_s
        self.windows: dict[str, Usage] = {}
        self._pixels: dict[str, str] = {}
        self._focused: str | None = None
        self._focused_since = 0.0
        self._known = known or {}
        # No file from an earlier run: the first sample estimates the ages.
        self._estimate = known is None

    def update(self, clients: Iterable[dict], focused: str | None, now: float) -> None:
        """Full scan: add and drop windows, and let a held focus count."""
        present = {str(c.get("address")): int(c.get("pid") or 0) for c in clients}
        for addr, pid in present.items():
            u = self.windows.get(addr)
            if u is None or u.pid != pid:
                old = self._known.pop(addr, None)
                # An address can be reused by a later window: the pid must match too.
                self.windows[addr] = Usage(**old) if old and old.get("pid") == pid else Usage(pid, now)
                self._pixels.pop(addr, None)
        for addr in [a for a in self.windows if a not in present]:
            del self.windows[addr]
            self._pixels.pop(addr, None)
        self.focus(focused, now)
        self._dwell(now)

    def focus(self, address: str | None, now: float) -> None:
        if address == self._focused:
            return
        self._dwell(now)  # the window being left
        self._focused, self._focused_since = address, now

    def _dwell(self, now: float) -> None:
        u = self.windows.get(self._focused) if self._focused else None
        if u is not None and now - self._focused_since >= DWELL_S:
            u.last_used = max(u.last_used, now)

    def changed(self, address: str, ts: float) -> None:
        """The window's content changed at `ts`."""
        u = self.windows.get(address)
        if u is None or ts <= u.burst_last:
            return
        if ts - u.burst_last > GAP_S:
            u.burst_start = ts
        u.burst_last = ts
        if ts - u.burst_start >= SUSTAIN_S:
            u.last_used = max(u.last_used, ts)

    def feed(self, samples: dict[str, Sample], now: float) -> None:
        for addr, s in samples.items():
            u = self.windows.get(addr)
            if u is None:
                continue  # closed while the sample was taken
            if s.pty_mtime is not None and s.pty_mtime > u.pty_mtime:
                u.pty_mtime = s.pty_mtime
                self.changed(addr, s.pty_mtime)
            if s.pixels is not None:
                before = self._pixels.get(addr)
                self._pixels[addr] = s.pixels
                if before is not None and before != s.pixels:
                    self.changed(addr, now)

    def estimate(self, samples: dict[str, Sample], order: dict[str, int], finished: dict[str, float]) -> bool:
        """First run only: ages from before tracking began, instead of all zero.

        A terminal was last used when it last read input or its agent last finished.
        Any other window gets the median of the terminals nearest to it in the
        compositor's focus order (`order`: address -> focusHistoryID)."""
        if not self._estimate:
            return False
        self._estimate = False
        used = {a: max(s.pty_atime, finished.get(a, 0.0)) for a, s in samples.items() if s.pty_atime is not None}
        for addr, u in self.windows.items():
            if addr == self._focused:
                continue
            if addr in used:
                u.last_used = min(u.last_used, used[addr])
            elif used:
                near = sorted(used, key=lambda a: abs(order.get(a, 0) - order.get(addr, 0)))[:NEIGHBOURS]
                u.last_used = min(u.last_used, median(used[a] for a in near))
        return True

    def tags(self, now: float) -> dict[str, str]:
        out = {}
        for addr, u in self.windows.items():
            level = stale_level(now - u.last_used, self.start_s, self.full_s)
            if level:
                out[addr] = STALE_TAGS[level - 1]
        return out

    def snapshot(self) -> dict:
        return {addr: asdict(u) for addr, u in self.windows.items()}


# --------------------------------------------------------------------------- #
# I/O (worker thread)
# --------------------------------------------------------------------------- #


def _pty_of(pid: int) -> str | None:
    """/dev/pts/N if the process' controlling terminal is a pty."""
    try:
        s = open(f"/proc/{pid}/stat").read()
    except OSError:
        return None
    dev = int(s[s.rindex(")") + 2 :].split()[4])
    major, minor = os.major(dev), os.minor(dev)
    return f"/dev/pts/{(major - 136) * 256 + minor}" if 136 <= major <= 143 else None


def window_ptys(window_pid: int, kids: dict[int, list[int]]) -> set[str]:
    """The ptys a terminal opened: its nearest descendants that have one."""
    out: set[str] = set()
    todo = list(kids.get(window_pid, []))
    while todo:
        pid = todo.pop()
        pty = _pty_of(pid)
        if pty is not None:
            out.add(pty)
        else:
            todo.extend(kids.get(pid, []))
    return out


def pixel_targets(clients: list[dict], visible: set[int]) -> dict[str, str]:
    """address -> grim geometry of each non-terminal window that can be seen now."""
    shown = [c for c in clients if (c.get("workspace") or {}).get("id") in visible
             and c.get("mapped", True) and not c.get("hidden")]
    covered = {c["workspace"]["id"] for c in shown if c.get("fullscreen")}
    out = {}
    for c in shown:
        if c.get("class") in TERMINALS or (c["workspace"]["id"] in covered and not c.get("fullscreen")):
            continue
        (x, y), (w, h) = c["at"], c["size"]
        if w > 4 * INSET and h > 4 * INSET:
            out[str(c["address"])] = f"{x + INSET},{y + INSET} {w - 2 * INSET}x{h - 2 * INSET}"
    return out


def pixel_hash(geometry: str) -> str:
    """Only the hash leaves this function: the image is never stored."""
    proc = subprocess.run(["grim", "-t", "ppm", "-g", geometry, "-"], capture_output=True,
                          timeout=CAPTURE_TIMEOUT_S, check=True)
    return hashlib.blake2b(proc.stdout, digest_size=16).hexdigest()


def sample(clients: list[dict], visible: set[int]) -> tuple[dict[str, Sample], list[str]]:
    """Look at every window once. Returns the samples and what went wrong."""
    out: dict[str, Sample] = {}
    errors: list[str] = []
    kids = children_map()
    for c in clients:
        if c.get("class") not in TERMINALS:
            continue
        stats = []
        for pty in window_ptys(int(c.get("pid") or 0), kids):
            try:
                stats.append(os.stat(pty))
            except FileNotFoundError:
                pass  # its program just exited
        if stats:
            out[str(c["address"])] = Sample(max(s.st_mtime for s in stats), max(s.st_atime for s in stats))
    for addr, geometry in pixel_targets(clients, visible).items():
        try:
            out[addr] = Sample(pixels=pixel_hash(geometry))
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"capture of {addr} failed: {exc}")
    return out, errors


def load(path: Path) -> dict | None:
    """The saved windows; None if there is no file yet."""
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None
