"""hyprmeta: meta workspaces for Hyprland.

A *meta workspace* is a named offset. Every monitor has a base workspace
(left to right, e.g. 4 5 6); switching to the meta workspace "taxes" with
offset 10 shows 14 15 16 across the same monitors. All state lives in two
small JSON files; every change to the compositor goes through `hyprctl`.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

__all__ = ["main", "Hypr", "Store"]

ASSETS = Path(__file__).resolve().parent / "assets"

# Menu lines are "<glyph>  <name><two or more spaces><workspaces>".
GLYPH_CURRENT = "●"
GLYPH_OTHER = "○"
GLYPH_NEW = "＋"
NEW_ENTRY = f"{GLYPH_NEW}  new meta workspace"

Runner = Callable[[Sequence[str]], str]


class HyprmetaError(Exception):
    """A user-facing failure; the CLI prints it and exits 1."""


# --------------------------------------------------------------------------- #
# hyprctl access
# --------------------------------------------------------------------------- #


def hypr_instance_dir() -> str:
    """$XDG_RUNTIME_DIR/hypr/<instance>: $HYPRLAND_INSTANCE_SIGNATURE, else the newest one."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        raise HyprmetaError("XDG_RUNTIME_DIR is not set")
    hypr_dir = os.path.join(runtime, "hypr")
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    if sig:
        return os.path.join(hypr_dir, sig)
    try:
        candidates = sorted((os.path.join(hypr_dir, d) for d in os.listdir(hypr_dir)),
                            key=os.path.getmtime, reverse=True)
    except OSError as exc:
        raise HyprmetaError(f"HYPRLAND_INSTANCE_SIGNATURE unset and {hypr_dir} unreadable: {exc}") from None
    if not candidates:
        raise HyprmetaError("HYPRLAND_INSTANCE_SIGNATURE unset and no instance dir under $XDG_RUNTIME_DIR/hypr")
    return candidates[0]


def hypr_request(request: str, timeout: float = 5.0) -> str:
    """One request on Hyprland's request socket, read until Hyprland closes it.

    hyprctl stops reading at the first short read (`while (sizeWritten == BUFFER_SIZE)`
    in Hyprland 0.52's hyprctl/src/main.cpp), and under load a read returns less while
    Hyprland is still writing: `hyprctl -j clients` came back cut off at ~36 or ~73 KB
    90-170 times a day here (Nov 28 - Dec 2 2026), each one a failed scan. Hyprland's
    socket is blocking, so it writes the whole reply, then closes the connection."""
    path = os.path.join(hypr_instance_dir(), ".socket.sock")
    chunks = []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        try:
            s.connect(path)
            s.sendall(request.encode())
            while chunk := s.recv(65536):
                chunks.append(chunk)
        except OSError as exc:  # TimeoutError included
            raise HyprmetaError(f"Hyprland socket {path}, request {request!r}: {exc}") from None
    return b"".join(chunks).decode(errors="replace")


# Compositor queries read whole from the socket. Not `instances`: hyprctl answers that
# itself from $XDG_RUNTIME_DIR/hypr (the socket says "unknown request").
SOCKET_QUERIES = frozenset({"clients", "monitors", "workspaces", "activewindow", "activeworkspace"})


def _run_hyprctl(args: Sequence[str]) -> str:
    if len(args) == 2 and args[0] == "-j" and args[1] in SOCKET_QUERIES:
        return hypr_request(f"j/{args[1]}")
    proc = subprocess.run(
        ["hyprctl", *args], capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        raise HyprmetaError(
            f"hyprctl {' '.join(args)} failed (rc {proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc.stdout


@dataclass(frozen=True)
class Monitor:
    name: str
    x: int
    active_ws: int
    focused: bool


class Hypr:
    """Thin wrapper over hyprctl. `run` is injectable for tests."""

    def __init__(self, run: Runner = _run_hyprctl) -> None:
        self._run = run

    def _json(self, what: str):  # noqa: ANN202
        # strict=False: Hyprland writes window titles into its JSON without
        # escaping control characters, and one such title (it happens a few
        # hundred times a day here) made every `clients` scan fail.
        return json.loads(self._run(["-j", what]), strict=False)

    def monitors(self) -> list[Monitor]:
        raw = self._json("monitors")
        mons = [
            Monitor(
                name=m["name"],
                x=int(m["x"]),
                active_ws=int(m["activeWorkspace"]["id"]),
                focused=bool(m.get("focused", False)),
            )
            for m in raw
        ]
        if not mons:
            raise HyprmetaError("hyprctl reports no monitors")
        return sorted(mons, key=lambda m: m.x)

    def clients(self) -> list[dict]:
        return self._json("clients")

    def workspace_monitors(self) -> dict[int, str]:
        raw = self._json("workspaces")
        return {int(w["id"]): w["monitor"] for w in raw}

    def _monitor_name(self, monitor_id: int) -> str:
        # clients / activewindow report the monitor ID; dispatchers want the name.
        for m in self._json("monitors"):
            if int(m["id"]) == monitor_id:
                return str(m["name"])
        raise HyprmetaError(f"window is on unknown monitor id {monitor_id}")

    def active_window_monitor(self) -> str:
        raw = self._json("activewindow")
        if not raw or "monitor" not in raw:
            raise HyprmetaError("no focused window")
        return self._monitor_name(int(raw["monitor"]))

    def window_monitor(self, address: str) -> str:
        c = next((c for c in self.clients() if c.get("address") == address), None)
        if c is None:
            raise HyprmetaError(f"no window with address {address}")
        return self._monitor_name(int(c["monitor"]))

    def cursor(self) -> tuple[int, int]:
        text = self._run(["cursorpos"]).strip()
        try:
            xs, ys = text.split(",")
            return int(xs), int(ys)
        except ValueError as exc:
            raise HyprmetaError(f"unparseable cursorpos output: {text!r}") from exc

    def batch(self, dispatches: Sequence[str]) -> None:
        if not dispatches:
            return
        self._run(["--batch", "; ".join(f"dispatch {d}" for d in dispatches)])


# --------------------------------------------------------------------------- #
# config + state
# --------------------------------------------------------------------------- #


def _xdg(var: str, default: str) -> Path:
    return Path(os.environ.get(var) or Path.home() / default)


def config_path() -> Path:
    override = os.environ.get("HYPRMETA_CONFIG")
    if override:
        return Path(override)
    return _xdg("XDG_CONFIG_HOME", ".config") / "hyprmeta" / "config.json"


def state_path() -> Path:
    override = os.environ.get("HYPRMETA_STATE")
    if override:
        return Path(override)
    return _xdg("XDG_STATE_HOME", ".local/state") / "hyprmeta" / "state.json"


# `{assets}` expands to the package's assets directory (wofi config + styles).
DEFAULT_MENU = (
    "wofi --dmenu --conf {assets}/wofi.conf --style {assets}/wofi.css "
    '--prompt "meta workspace"'
)
# The new-name dialog shows NEW_HINT as its only line, which keeps wofi's focus
# on the list so the GTK placeholder (prompt) stays visible; --exec-search makes
# Enter return the typed text regardless of that line. Sizing: wofi 1.4 ignores
# --height/--lines for the surface once entries arrive; dynamic_lines with
# lines=3 measured 131 px = input + one hint row (lines=2 clips the row).
DEFAULT_MENU_NEW = (
    "wofi --dmenu --conf {assets}/wofi.conf --style {assets}/wofi-new.css "
    "--exec-search -D dynamic_lines=true -D lines=3 "
    '--prompt "＋ name for the new meta workspace"'
)
NEW_HINT = "ᴛʏᴘᴇ ᴀ ɴᴀᴍᴇ · ᴇɴᴛᴇʀ ᴄʀᴇᴀᴛᴇs ɪᴛ · ᴇsᴄ ᴄᴀɴᴄᴇʟs"


@dataclass
class Config:
    base: list[int]
    step: int = 10
    menu: str = DEFAULT_MENU
    menu_new: str = DEFAULT_MENU_NEW
    # Typed text that matches exactly one meta switches after this pause, so the
    # rest of a name typed in one go stays in the picker. 0 = wait for Enter.
    unique_commit_s: float = 0.25
    # Border of a window nobody used: starts to change after stale_after_h hours,
    # reaches the last colour at stale_full_h. stale_after_h 0 = off.
    stale_after_h: float = 4.0
    stale_full_h: float = 168.0

    @classmethod
    def load(cls, path: Path) -> "Config":
        if not path.exists():
            raise HyprmetaError(
                f"no config at {path}; run `hyprmeta init` while the monitors "
                "show the workspaces you want as the base layout"
            )
        data = json.loads(path.read_text())
        base = [int(b) for b in data["base"]]
        if not base:
            raise HyprmetaError(f"{path}: `base` must list one workspace per monitor")
        step = int(data.get("step", 10))
        if step <= 0:
            raise HyprmetaError(f"{path}: `step` must be positive")
        unique_commit_s = float(data.get("unique_commit_s", 0.25))
        if unique_commit_s < 0:
            raise HyprmetaError(f"{path}: `unique_commit_s` must be >= 0 (0 disables it)")
        stale_after_h = float(data.get("stale_after_h", 4.0))
        stale_full_h = float(data.get("stale_full_h", 168.0))
        if stale_after_h < 0 or stale_full_h <= stale_after_h:
            raise HyprmetaError(f"{path}: need 0 <= `stale_after_h` < `stale_full_h` (stale_after_h 0 = off)")
        return cls(
            base=base,
            step=step,
            menu=str(data.get("menu", DEFAULT_MENU)),
            menu_new=str(data.get("menu_new", DEFAULT_MENU_NEW)),
            unique_commit_s=unique_commit_s,
            stale_after_h=stale_after_h,
            stale_full_h=stale_full_h,
        )

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {"base": self.base, "step": self.step, "menu": self.menu, "menu_new": self.menu_new,
                 "unique_commit_s": self.unique_commit_s,
                 "stale_after_h": self.stale_after_h, "stale_full_h": self.stale_full_h},
                indent=2,
            )
            + "\n"
        )


@dataclass
class Store:
    """Named offsets plus when each one was last opened.

    `recent` is the most-recently-opened order (index 0 = current), kept in
    sync with `last_used` (epoch seconds) on every `touch`.
    """

    metas: dict[str, int]
    recent: list[str]
    last_used: dict[str, float] | None = None
    # Where the cursor was when each meta was last left: a switch puts it back.
    cursors: dict[str, list[int]] | None = None

    def __post_init__(self) -> None:
        if self.last_used is None:
            self.last_used = {}
        if self.cursors is None:
            self.cursors = {}

    @classmethod
    def load(cls, path: Path) -> "Store":
        if not path.exists():
            return cls(metas={}, recent=[])
        data = json.loads(path.read_text())
        metas = {str(k): int(v) for k, v in data.get("metas", {}).items()}
        recent = [n for n in data.get("recent", []) if n in metas]
        last_used = {
            str(k): float(v) for k, v in data.get("last_used", {}).items() if str(k) in metas
        }
        cursors = {
            str(k): [int(v[0]), int(v[1])] for k, v in data.get("cursors", {}).items() if str(k) in metas
        }
        return cls(metas=metas, recent=recent, last_used=last_used, cursors=cursors)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {"metas": self.metas, "recent": self.recent, "last_used": self.last_used,
                 "cursors": self.cursors},
                indent=2,
            )
            + "\n"
        )
        os.replace(tmp, path)

    def offset(self, name: str) -> int:
        if name not in self.metas:
            raise HyprmetaError(
                f"unknown meta workspace {name!r} (known: {', '.join(self.ordered()) or 'none'})"
            )
        return self.metas[name]

    def name_for_offset(self, offset: int) -> str | None:
        for name, off in self.metas.items():
            if off == offset:
                return name
        return None

    def ordered(self) -> list[str]:
        """Most recently opened first; never-opened ones last, alphabetically."""
        assert self.last_used is not None
        used = sorted(
            (n for n in self.metas if n in self.last_used),
            key=lambda n: -self.last_used[n],  # type: ignore[index]
        )
        legacy = [n for n in self.recent if n in self.metas and n not in self.last_used]
        rest = sorted(n for n in self.metas if n not in self.last_used and n not in legacy)
        return [*used, *legacy, *rest]

    def touch(self, name: str, now: float | None = None) -> None:
        assert self.last_used is not None
        self.last_used[name] = time.time() if now is None else now
        self.recent = [name, *[n for n in self.recent if n != name]]

    def next_free_offset(self, step: int) -> int:
        used = set(self.metas.values())
        candidate = 0
        while candidate in used:
            candidate += step
        return candidate

    def create(self, name: str, offset: int) -> None:
        name = validate_name(name)
        if name in self.metas:
            raise HyprmetaError(f"meta workspace {name!r} already exists")
        owner = self.name_for_offset(offset)
        if owner is not None:
            raise HyprmetaError(f"offset {offset} is already used by {owner!r}")
        if offset < 0:
            raise HyprmetaError("offset must be >= 0")
        self.metas[name] = offset

    def remove(self, name: str) -> None:
        assert self.last_used is not None and self.cursors is not None
        self.offset(name)
        del self.metas[name]
        self.recent = [n for n in self.recent if n != name]
        self.last_used.pop(name, None)
        self.cursors.pop(name, None)

    def rename(self, old: str, new: str) -> str:
        """Give meta `old` the name `new` (its offset, history and cursor spot move
        along). Returns the validated name; renaming to the same name is a no-op."""
        assert self.last_used is not None and self.cursors is not None
        new = validate_name(new)
        off = self.offset(old)
        if new == old:
            return new
        if new in self.metas:
            raise HyprmetaError(f"meta workspace {new!r} already exists")
        del self.metas[old]
        self.metas[new] = off
        self.recent = [new if n == old else n for n in self.recent]
        if old in self.last_used:
            self.last_used[new] = self.last_used.pop(old)
        if old in self.cursors:
            self.cursors[new] = self.cursors.pop(old)
        return new


def socket_path() -> str:
    """The resident daemon's command socket."""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or os.environ.get("TMPDIR") or "/tmp"
    return os.path.join(runtime, "hyprmeta.sock")


def daemon_send(command: str, timeout: float = 1.0) -> str | None:
    """Send one command to the daemon.

    Returns None only when NO daemon is listening (no socket, or nothing
    accepting). A daemon that accepts but does not answer is an error — never
    fall through to the menu command in that case, that hides a stuck daemon.
    """
    path = socket_path()
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(path)
    except (FileNotFoundError, ConnectionRefusedError):
        return None
    except OSError as exc:
        raise HyprmetaError(f"cannot connect to the daemon socket {path}: {exc}")
    try:
        s.sendall(command.encode())
        reply = s.recv(256).decode(errors="replace").strip()
    except socket.timeout:
        raise HyprmetaError(
            f"the daemon at {path} accepted {command!r} but did not answer within {timeout}s "
            "(main loop stuck? see `journalctl --user -u hyprmeta-daemon`)"
        )
    except OSError as exc:
        raise HyprmetaError(f"daemon socket error: {exc}")
    finally:
        s.close()
    return reply


def fuzzy_score(query: str, text: str) -> float | None:
    """Subsequence match score (higher is better), None when `query` is not in `text`.

    Case-insensitive. Rewards a prefix match, contiguous runs and word starts;
    penalises gaps. Ties are broken by the caller (recency order).
    """
    q = query.lower()
    t = text.lower()
    if not q:
        return 0.0
    score = 0.0
    pos = 0
    prev = -2
    for ch in q:
        idx = t.find(ch, pos)
        if idx < 0:
            return None
        if idx == 0:
            score += 10.0  # prefix
        elif idx == prev + 1:
            score += 6.0  # contiguous
        elif t[idx - 1] in " -_./":
            score += 4.0  # word start
        score -= max(0, idx - prev - 1) * 0.5  # gap
        prev = idx
        pos = idx + 1
    score -= (len(t) - len(q)) * 0.1  # prefer shorter targets
    return score


def humanize_ago(seconds: float) -> str:
    """Coarse, one-unit relative time: `just now`, `5 min ago`, `3 h ago`, `2 d ago`."""
    s = max(0.0, seconds)
    if s < 45:
        return "just now"
    minutes = round(s / 60)
    if minutes < 90:
        return f"{minutes} min ago"
    hours = round(s / 3600)
    if hours < 36:
        return f"{hours} h ago"
    days = round(s / 86400)
    if days < 14:
        return f"{days} d ago"
    weeks = round(s / 604800)
    if weeks < 9:
        return f"{weeks} wk ago"
    months = round(s / 2629800)
    if months < 18:
        return f"{months} mo ago"
    return f"{round(s / 31557600)} yr ago"


def validate_name(name: str) -> str:
    name = name.strip()
    if not name:
        raise HyprmetaError("meta workspace name must not be empty")
    if name == NEW_ENTRY or name[0] in (GLYPH_CURRENT, GLYPH_OTHER, GLYPH_NEW):
        raise HyprmetaError(f"{name!r} is reserved")
    if "\t" in name or "\n" in name or "  " in name:
        raise HyprmetaError("meta workspace name must not contain tabs, newlines or double spaces")
    return name


# --------------------------------------------------------------------------- #
# core operations
# --------------------------------------------------------------------------- #


class App:
    def __init__(self, hypr: Hypr, cfg: Config, store: Store, store_file: Path) -> None:
        self.hypr = hypr
        self.cfg = cfg
        self.store = store
        self.store_file = store_file

    # -- geometry ---------------------------------------------------------- #

    def monitors(self) -> list[Monitor]:
        mons = self.hypr.monitors()
        if len(mons) != len(self.cfg.base):
            raise HyprmetaError(
                f"config has {len(self.cfg.base)} base workspaces but Hyprland "
                f"reports {len(mons)} monitors ({', '.join(m.name for m in mons)}); "
                "re-run `hyprmeta init` or edit the config"
            )
        return mons

    def workspaces_for(self, offset: int) -> list[int]:
        return [b + offset for b in self.cfg.base]

    def current_offset(self, mons: Sequence[Monitor] | None = None) -> int | None:
        """The offset every monitor agrees on, or None when they disagree."""
        mons = list(mons) if mons is not None else self.monitors()
        offsets = {m.active_ws - b for m, b in zip(mons, self.cfg.base)}
        if len(offsets) != 1:
            return None
        return offsets.pop()

    def current_name(self) -> str | None:
        off = self.current_offset()
        if off is None:
            return None
        return self.store.name_for_offset(off)

    # -- actions ----------------------------------------------------------- #

    def resolve(self, name: str) -> str:
        """Expand `-` to the previously used meta workspace."""
        if name != "-":
            return name
        if len(self.store.recent) < 2:
            raise HyprmetaError("no previous meta workspace to switch back to")
        return self.store.recent[1]

    def show_workspaces(self, targets: Sequence[int], cursor: Sequence[int] | None = None) -> None:
        """Put workspace targets[i] on monitor i (left to right) in ONE hyprctl batch.

        Monitors already showing their target are skipped; focus returns to the
        monitor that had it and the cursor to where it was, so only the
        workspaces change. With `cursor` the cursor goes THERE instead (even when
        no workspace changes), and follow_mouse focuses the window under it.
        """
        mons = self.monitors()
        focused = next((m for m in mons if m.focused), mons[0])
        cx, cy = cursor if cursor is not None else self.hypr.cursor()
        dispatches = self._workspace_dispatches(mons, targets)
        if dispatches:
            dispatches.append(f"focusmonitor {focused.name}")
        if dispatches or cursor is not None:
            dispatches.append(f"movecursor {cx} {cy}")
        self.hypr.batch(dispatches)

    @staticmethod
    def _workspace_dispatches(mons: Sequence[Monitor], targets: Sequence[int]) -> list[str]:
        """Dispatches that put targets[i] on monitor i, skipping monitors already there."""
        if len(targets) != len(mons):
            raise HyprmetaError(f"{len(targets)} target workspaces for {len(mons)} monitors")
        dispatches: list[str] = []
        for mon, ws in zip(mons, targets):
            if mon.active_ws == ws:
                continue
            dispatches.append(f"focusmonitor {mon.name}")
            # focusworkspaceoncurrentmonitor moves an existing workspace over
            # (if it lives elsewhere) and creates it if it does not exist yet.
            dispatches.append(f"focusworkspaceoncurrentmonitor {ws}")
        return dispatches

    def meta_of_workspace(self, ws: int) -> str | None:
        """The meta whose slot `ws` is (None: off the grid, e.g. a special workspace)."""
        for b in self.cfg.base:
            if ws >= b and (name := self.store.name_for_offset(ws - b)) is not None:
                return name
        return None

    def focus_window(self, address: str) -> str | None:
        """Show the meta holding window `address` on every monitor and focus the window,
        in ONE batch. `focuswindow` warps the cursor onto it, so follow_mouse keeps it
        there. The meta left behind remembers the cursor spot, as a recorded switch does.
        Returns the window's meta; None = off the grid (only the focus moves)."""
        c = next((c for c in self.hypr.clients() if str(c.get("address")) == address), None)
        if c is None:
            raise HyprmetaError(f"no window {address}")
        name = self.meta_of_workspace(int((c.get("workspace") or {}).get("id") or 0))
        mons = self.monitors()
        dispatches: list[str] = []
        if name is not None and name != self.current_name():
            self.leave_here()
            dispatches = self._workspace_dispatches(mons, self.workspaces_for(self.store.offset(name)))
        self.hypr.batch([*dispatches, f"focuswindow address:{address}"])
        if dispatches:
            self.store.touch(name)
            self.store.save(self.store_file)
        return name

    def leave(self, name: str | None, cursor: Sequence[int]) -> None:
        """Remember `cursor` as the spot to return to in meta `name` (saved by the
        next recorded switch). None = off-grid: there is no meta to remember."""
        assert self.store.cursors is not None
        if name is not None:
            self.store.cursors[name] = [int(cursor[0]), int(cursor[1])]

    def leave_here(self) -> None:
        """`leave` the meta shown right now at the cursor's current spot."""
        self.leave(self.current_name(), self.hypr.cursor())

    def switch(self, name: str, record: bool = True, restore_cursor: bool = True) -> list[int]:
        """Show meta `name` on every monitor. `record=False` = a picker preview:
        shown, but NOT counted as opened (no MRU / last-opened update), and the
        cursor stays put. A recorded switch puts the cursor back where it was
        when you last left `name` (see `leave`), so you land in that window;
        `restore_cursor=False` keeps it where it is (moving a window along)."""
        assert self.store.cursors is not None
        name = self.resolve(name)
        targets = self.workspaces_for(self.store.offset(name))
        back = self.store.cursors.get(name) if record and restore_cursor else None
        self.show_workspaces(targets, back)
        if record:
            self.store.touch(name)
            self.store.save(self.store_file)
        return targets

    def move_window(self, name: str, follow: bool = False, address: str | None = None) -> int:
        """Move a window to the same monitor slot in meta `name`.

        `address` pins the window (the picker passes the one that was focused
        when it opened); without it the currently focused window moves.
        """
        offset = self.store.offset(name)
        mons = self.monitors()
        if address is None:
            mon_name = self.hypr.active_window_monitor()
        else:
            mon_name = self.hypr.window_monitor(address)
        slot = next((i for i, m in enumerate(mons) if m.name == mon_name), None)
        if slot is None:
            raise HyprmetaError(f"the window's monitor {mon_name!r} is not in the layout")
        ws = self.cfg.base[slot] + offset
        target = f"{ws},address:{address}" if address else f"{ws}"
        self.hypr.batch([f"movetoworkspacesilent {target}"])
        if follow:  # you go WITH the window: the cursor stays on its slot
            self.switch(name, restore_cursor=False)
        return ws

    def goto_slot(self, n: int) -> int:
        """Workspace `n` relative to the current meta (Super+N replacement)."""
        off = self.current_offset()
        if off is None:
            raise HyprmetaError("monitors disagree on the current meta workspace; switch first")
        ws = n + off
        self.hypr.batch([f"workspace {ws}"])
        return ws

    def move_to_slot(self, n: int, silent: bool = False) -> int:
        off = self.current_offset()
        if off is None:
            raise HyprmetaError("monitors disagree on the current meta workspace; switch first")
        ws = n + off
        self.hypr.batch([f"{'movetoworkspacesilent' if silent else 'movetoworkspace'} {ws}"])
        return ws

    def create(self, name: str, offset: int | None) -> int:
        if offset is None:
            offset = self.store.next_free_offset(self.cfg.step)
        self.store.create(name, offset)
        self.store.save(self.store_file)
        return offset

    def rename(self, old: str, new: str) -> str:
        """Rename and save; returns the validated new name. Windows are untouched."""
        name = self.store.rename(old, new)
        self.store.save(self.store_file)
        return name

    def remove_empty(self, name: str) -> None:
        """Forget meta `name`, but only if none of its workspaces holds a window
        right now (asked live: the picker's window counts can be seconds old)."""
        wss = set(self.workspaces_for(self.store.offset(name)))
        n = sum(1 for c in self.hypr.clients() if (c.get("workspace") or {}).get("id") in wss)
        if n:
            raise HyprmetaError(f"meta workspace {name!r} still has {n} window(s); not deleted")
        self.store.remove(name)
        self.store.save(self.store_file)

    # -- picker ------------------------------------------------------------ #

    def age_label(self, name: str, now: float | None = None) -> str:
        """`current`, `never opened`, or how long ago it was opened."""
        assert self.store.last_used is not None
        ts = self.store.last_used.get(name)
        if ts is None:
            return "never opened"
        return humanize_ago((time.time() if now is None else now) - ts)

    def menu_lines(self, now: float | None = None) -> list[str]:
        """One aligned line per meta, most recently opened first.

        The current meta is left out: the top entry is then the previous one, so
        opening the picker and pressing Enter switches back to it.
        """
        cur = self.current_name()
        names = [n for n in self.store.ordered() if n != cur]
        width = max((len(n) for n in names), default=0) + 3
        lines = [f"{name:<{width}}{self.age_label(name, now)}" for name in names]
        lines.append(NEW_ENTRY)
        return lines

    @staticmethod
    def name_from_line(line: str) -> str:
        """Inverse of `menu_lines`; a typed query comes back unchanged."""
        line = line.strip()
        for glyph in (GLYPH_CURRENT, GLYPH_OTHER):
            prefix = f"{glyph}  "
            if line.startswith(prefix):
                line = line[len(prefix):]
                break
        return line.split("  ", 1)[0].strip()

    def resolve_pick(self, choice: str, prompt: Callable[[], str]) -> str:
        """Turn a menu selection into a meta name, creating one when asked."""
        choice = choice.rstrip("\n")
        if not choice:
            raise HyprmetaError("nothing selected")
        if choice == NEW_ENTRY:
            typed = prompt().strip()
            if not typed or typed == NEW_HINT:
                raise HyprmetaError("no name typed for the new meta workspace")
            name = validate_name(typed)
            self.create(name, None)
            return name
        name = self.name_from_line(choice)
        if name in self.store.metas:
            return name
        # A typed query that matched nothing: treat it as a new name.
        name = validate_name(name)
        self.create(name, None)
        return name


def expand_menu(command: str) -> str:
    return command.replace("{assets}", str(ASSETS))


class PickerLock:
    """One picker at a time: a second `pick` closes the first instead of stacking.

    The pid file holds the process-group id of the running picker, so killing
    it takes the menu child (wofi/fzf) down with the Python parent.
    """

    def __init__(
        self,
        path: Path | None = None,
        alive: Callable[[int], bool] | None = None,
        kill: Callable[[int], None] | None = None,
    ) -> None:
        runtime = os.environ.get("XDG_RUNTIME_DIR") or os.environ.get("TMPDIR") or "/tmp"
        self.path = path or Path(runtime) / "hyprmeta-pick.pid"
        self._alive = alive or self._pid_alive
        self._kill = kill or self._killpg

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return False
        return b"hyprmeta" in cmdline

    @staticmethod
    def _killpg(pgid: int) -> None:
        import signal

        os.killpg(pgid, signal.SIGTERM)

    def running(self) -> int | None:
        try:
            pid = int(self.path.read_text().strip())
        except (OSError, ValueError):
            return None
        return pid if self._alive(pid) else None

    def close_running(self) -> bool:
        pid = self.running()
        if pid is None:
            return False
        self._kill(pid)
        try:
            self.path.unlink()
        except OSError:
            pass
        return True

    def __enter__(self) -> "PickerLock":
        try:
            os.setpgrp()
        except OSError:
            pass  # already a group leader; killpg(pid) still reaches us
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(f"{os.getpid()}\n")
        return self

    def __exit__(self, *exc: object) -> None:
        try:
            if self.path.read_text().strip() == str(os.getpid()):
                self.path.unlink()
        except OSError:
            pass


def run_menu(command: str, lines: Sequence[str]) -> str:
    argv = shlex.split(expand_menu(command))
    if not argv:
        raise HyprmetaError("menu command is empty")
    # No trailing newline when there are no lines: wofi would show one empty,
    # selectable entry for it.
    stdin = "\n".join(lines) + "\n" if lines else ""
    proc = subprocess.run(argv, input=stdin, capture_output=True, text=True)
    if proc.returncode != 0:
        # Escape in the menu is a cancel, not an error worth a traceback.
        raise HyprmetaError("menu cancelled" if not proc.stderr.strip() else proc.stderr.strip())
    return proc.stdout.strip("\n")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hyprmeta", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="write the config from the workspaces the monitors show now")
    s.add_argument("--name", default="home", help="name for the offset-0 meta (default: home)")
    s.add_argument("--step", type=int, default=10)
    s.add_argument("--force", action="store_true", help="overwrite an existing config")

    sub.add_parser("list", help="list meta workspaces (most recent first)")
    sub.add_parser("current", help="print the current meta workspace name")

    s = sub.add_parser("switch", help="show a meta workspace on every monitor")
    s.add_argument("name", help="meta name, or `-` for the previous one")
    s.add_argument("--create", action="store_true", help="create it if unknown")

    s = sub.add_parser("create", help="define a meta workspace")
    s.add_argument("name")
    s.add_argument("--offset", type=int, default=None, help="default: next free multiple of step")

    s = sub.add_parser("remove", help="forget a meta workspace (windows are untouched)")
    s.add_argument("name")

    s = sub.add_parser("rename", help="rename a meta workspace (windows are untouched)")
    s.add_argument("old")
    s.add_argument("new")

    s = sub.add_parser("move", help="move the focused window to the same slot in another meta")
    s.add_argument("name")
    s.add_argument("--follow", action="store_true", help="switch there afterwards")

    s = sub.add_parser("pick", help="open the picker (the resident daemon if running, else the menu command)")
    s.add_argument("--move", action="store_true", help="move the focused window instead of switching")
    s.add_argument("--follow", action="store_true", help="with --move: switch there afterwards")
    s.add_argument("--menu", default=None, help="override the menu command from the config")
    s.add_argument("--no-daemon", action="store_true", help="always use the menu command")

    sub.add_parser("daemon", help="run the resident GTK picker (global shortcuts hyprmeta:pick / pick-move)")

    s = sub.add_parser("layout", help="snapshots of every window + what each terminal runs; restore them")
    lsub = s.add_subparsers(dest="layout_cmd", required=True)
    lsub.add_parser("save", help="snapshot now (the daemon also saves on every change)")
    lsub.add_parser("list", help="saved snapshots, newest first")
    ls = lsub.add_parser("show", help="where every window is and what each terminal runs")
    ls.add_argument("--from", dest="source", default="live",
                    help="live (default), latest, previous, a number from `hyprmeta layout list`, or a file")
    lr = lsub.add_parser("restore", help="reopen missing terminals, resuming their sessions, and rebuild their workspaces")
    lr.add_argument("--from", dest="source", default="previous",
                    help="previous (default: the last state of the Hyprland session before this one), latest, "
                         "a number from `hyprmeta layout list`, or a file")
    lr.add_argument("--workspace", type=int, action="append", help="only this workspace (repeatable)")
    lr.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")

    s = sub.add_parser("agents", help="agent status per meta workspace (from the daemon's snapshot)")
    s.add_argument("--waybar", action="store_true", help="print a waybar custom-module JSON line")
    s.add_argument("--follow", action="store_true", help="with --waybar: keep printing when the snapshot changes")
    s.add_argument("--row", action="store_true", help="with --waybar: all metas on one line (horizontal bar)")
    s.add_argument("--wrap", type=int, default=0, metavar="CELLS",
                   help="with --row: start a new line before a line would pass CELLS characters (0 = never)")

    s = sub.add_parser("goto", help="workspace N relative to the current meta (for Super+N binds)")
    s.add_argument("n", type=int)

    s = sub.add_parser("focus", help="show the meta holding a window on every monitor and focus the "
                       "window; the daemon keeps the finished marks of the windows passed on the way")
    s.add_argument("address", help="the window's address, as `hyprctl clients` prints it (0x...)")

    s = sub.add_parser("moveto", help="move the focused window to slot N of the current meta")
    s.add_argument("n", type=int)
    s.add_argument("--silent", action="store_true")

    return p


def cmd_init(args: argparse.Namespace, hypr: Hypr) -> int:
    cfg_file = config_path()
    if cfg_file.exists() and not args.force:
        raise HyprmetaError(f"{cfg_file} exists; pass --force to overwrite")
    mons = hypr.monitors()
    cfg = Config(base=[m.active_ws for m in mons], step=args.step)
    cfg.save(cfg_file)
    store = Store.load(state_path())
    if args.name not in store.metas:
        if store.name_for_offset(0) is None:
            store.create(args.name, 0)
            store.touch(args.name)
            store.save(state_path())
    print(
        f"wrote {cfg_file}: base {' '.join(str(b) for b in cfg.base)} "
        f"({', '.join(m.name for m in mons)}), step {cfg.step}"
    )
    return 0


def cmd_agents(args: argparse.Namespace) -> int:
    from .agents import agents_file, render_waybar  # lazy: agents imports this module

    if args.wrap < 0:
        raise HyprmetaError("--wrap must be >= 0 (0 = never wrap)")
    if args.wrap and not args.row:
        raise HyprmetaError("--wrap only applies to --row")
    path = agents_file()

    def load() -> dict:
        try:
            return json.loads(path.read_text())
        except FileNotFoundError:
            raise HyprmetaError(f"no agent snapshot at {path}; is `hyprmeta daemon` running?")
        except ValueError as exc:
            raise HyprmetaError(f"unreadable agent snapshot {path}: {exc}")

    order = Store.load(state_path()).ordered()
    if not args.waybar:
        print(json.dumps(load(), indent=2))
        return 0
    last_mtime = None
    while True:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = None
        if mtime != last_mtime:
            last_mtime = mtime
            try:
                snap = load()
            except HyprmetaError as exc:
                line = {"text": "hyprmeta: no daemon", "tooltip": str(exc), "class": "error"}
            else:
                # picker order (most recently opened first), current meta included
                names = Store.load(state_path()).ordered() or order
                line = render_waybar(snap, names, row=args.row, wrap=args.wrap)
            print(json.dumps(line), flush=True)
        if not args.follow:
            return 0
        time.sleep(0.5)


def _snapshot_source(source: str, hypr: Hypr) -> dict:
    from . import layout

    if source == "live":
        return layout.take_snapshot(hypr)
    inst = layout.current_instance(hypr)
    if source == "latest":
        path = layout.instance_dir({"instance": inst}) / "latest.json"
    elif source.isdigit():
        snaps = layout.list_snapshots()
        if int(source) >= len(snaps):
            raise HyprmetaError(f"only {len(snaps)} saved snapshots (see `hyprmeta layout list`)")
        path = snaps[int(source)]
    elif source == "previous":
        path = layout.previous_instance_latest(inst["sig"])
        if path is None:
            raise HyprmetaError("no snapshot from a Hyprland session before this one; "
                                "pick one with --from (see `hyprmeta layout list`)")
    else:
        path = Path(source)
    if not path.exists():
        raise HyprmetaError(f"no snapshot at {path}")
    print(f"snapshot: {path}", file=sys.stderr)
    return layout.load(path)


def _my_window(hypr: Hypr) -> str | None:
    """The terminal this command runs in, so a restore never moves it away."""
    by_pid = {int(c.get("pid") or 0): c["address"] for c in hypr.clients()}
    pid = os.getpid()
    for _ in range(12):
        if pid in by_pid:
            return by_pid[pid]
        try:
            stat = open(f"/proc/{pid}/stat").read()
            pid = int(stat[stat.rindex(")") + 2:].split()[1])
        except (OSError, ValueError):
            return None
        if pid <= 1:
            return None
    return None


def cmd_layout(args: argparse.Namespace, hypr: Hypr) -> int:
    from . import layout

    if args.layout_cmd == "save":
        print(layout.save(layout.take_snapshot(hypr)))
        return 0
    if args.layout_cmd == "list":
        for i, path in enumerate(layout.list_snapshots()[:40]):
            snap = json.loads(path.read_text())
            terms = sum(1 for w in snap["windows"] if w.get("terminal"))
            when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(snap["ts"]))
            print(f"{i:>3}  {when}  {len(snap['windows']):>3} windows {terms:>3} terminals  {path}")
        return 0
    snap = _snapshot_source(args.source, hypr)
    cfg = Config.load(config_path())
    store = Store.load(state_path())
    meta_of = {b + off: name for name, off in store.metas.items() for b in cfg.base}
    if args.layout_cmd == "show":
        print(layout.format_snapshot(snap, meta_of))
        return 0
    # restore
    from .restore import PARK_WS, Restorer, match_survivors

    clients = hypr.clients()
    survivors = match_survivors(snap, clients, set())
    only = set(args.workspace) if args.workspace else None
    plan = layout.plan_restore(snap, set(survivors), layout.live_sessions(clients=clients), only)
    print(layout.format_plan(plan))
    if args.dry_run or not plan["launch"]:
        print("dry run: nothing changed" if args.dry_run else "nothing to reopen")
        return 0
    r = Restorer(hypr)
    addr_of = dict(survivors)
    addr_of.update(r.launch(plan["launch"]))
    mine = _my_window(hypr)
    old = json.loads(hypr._run(["-j", "getoption", "dwindle:force_split"]))["int"]
    hypr._run(["keyword", "dwindle:force_split", "2"])
    try:
        for ws in sorted({w["workspace"] for w in plan["launch"]} | (only or set())):
            r.arrange(ws, [w for w in snap["windows"] if w["workspace"] == ws], addr_of, mine)
    finally:
        hypr._run(["keyword", "dwindle:force_split", str(old)])
    r.restore_view()
    if mine:
        r.dispatch("focuswindow", f"address:{mine}")
    print("\n".join(r.report) or "done")
    if any(line.startswith("FAILED") for line in r.report):
        return 1
    parked = [c for c in hypr.clients() if c["workspace"]["id"] == PARK_WS]
    if parked:
        print(f"{len(parked)} window(s) left on the parking workspace {PARK_WS}")
    return 0


def main(argv: Sequence[str] | None = None, hypr: Hypr | None = None) -> int:
    args = build_parser().parse_args(argv)
    hypr = hypr or Hypr()
    try:
        if args.cmd == "init":
            return cmd_init(args, hypr)
        if args.cmd == "daemon":
            from .daemon import run as run_daemon

            return run_daemon()
        if args.cmd == "agents":
            return cmd_agents(args)
        if args.cmd == "layout":
            return cmd_layout(args, hypr)
        if args.cmd == "pick" and not args.no_daemon:
            reply = daemon_send(("show-move-follow" if args.follow else "show-move") if args.move else "toggle")
            if reply is not None:
                print(f"daemon: {reply}")
                return 0 if reply in ("ok", "pong") else 1
        if args.cmd == "focus":
            # The daemon guards its agent tracker while the switch passes focus over other
            # windows. No daemon = no tracker whose marks that focus could clear: go direct.
            reply = daemon_send(f"focus {args.address}", timeout=10.0)
            if reply is not None:
                if not reply.startswith("ok"):
                    raise HyprmetaError(f"daemon: {reply}")
                print(reply[2:].strip() or "-")
                return 0

        cfg = Config.load(config_path())
        store_file = state_path()
        app = App(hypr, cfg, Store.load(store_file), store_file)

        if args.cmd == "list":
            cur = app.current_name()
            for name in app.store.ordered():
                ws = " ".join(str(w) for w in app.workspaces_for(app.store.metas[name]))
                mark = "*" if name == cur else " "
                age = "current" if name == cur else app.age_label(name)
                print(f"{mark} {name}\t{app.store.metas[name]:>4}\t{ws}\t{age}")
            if cur is None:
                off = app.current_offset()
                where = "monitors disagree" if off is None else f"offset {off} has no name"
                print(f"(current: none — {where})", file=sys.stderr)
        elif args.cmd == "current":
            cur = app.current_name()
            if cur is None:
                raise HyprmetaError("no meta workspace is active")
            print(cur)
        elif args.cmd == "switch":
            name = app.resolve(args.name)
            if args.create and name not in app.store.metas:
                app.create(name, None)
            app.leave_here()
            targets = app.switch(name)
            print(f"{name}: {' '.join(str(t) for t in targets)}")
        elif args.cmd == "create":
            off = app.create(args.name, args.offset)
            print(f"{args.name}: offset {off} -> {' '.join(str(t) for t in app.workspaces_for(off))}")
        elif args.cmd == "remove":
            app.store.remove(args.name)
            app.store.save(store_file)
        elif args.cmd == "rename":
            app.rename(args.old, args.new)
        elif args.cmd == "move":
            if args.follow:
                app.leave_here()
            ws = app.move_window(args.name, follow=args.follow)
            print(f"moved to workspace {ws} ({args.name})")
        elif args.cmd == "pick":
            lock = PickerLock()
            if lock.close_running():
                print("closed the open picker")
                return 0
            menu = args.menu or cfg.menu
            menu_new = args.menu or cfg.menu_new
            with lock:
                choice = run_menu(menu, app.menu_lines())
                name = app.resolve_pick(choice, lambda: run_menu(menu_new, [NEW_HINT]))
            if not args.move or args.follow:
                app.leave_here()
            if args.move:
                ws = app.move_window(name, follow=args.follow)
                print(f"moved to workspace {ws} ({name})")
            else:
                targets = app.switch(name)
                print(f"{name}: {' '.join(str(t) for t in targets)}")
        elif args.cmd == "goto":
            print(app.goto_slot(args.n))
        elif args.cmd == "focus":
            print(app.focus_window(args.address) or "-")
        elif args.cmd == "moveto":
            print(app.move_to_slot(args.n, silent=args.silent))
        else:  # pragma: no cover - argparse enforces the choices
            raise HyprmetaError(f"unknown command {args.cmd}")
    except HyprmetaError as exc:
        print(f"hyprmeta: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
