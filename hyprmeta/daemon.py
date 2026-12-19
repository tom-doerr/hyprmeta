"""Resident picker: a pre-built GTK layer-shell window shown on a global shortcut.

Why a daemon: a one-shot picker pays interpreter start, imports, hyprctl and a
GTK init on every keypress (~90 ms with wofi). Here the window is built once at
login; a keypress only has to map it, so trigger-to-visible is bounded by the
display's frame interval, not by code.

Trigger paths, fastest first:
  1. Hyprland global shortcuts `hyprmeta:pick` / `hyprmeta:pick-move` /
     `hyprmeta:pick-move-follow`
     (`bind = SUPER, SPACE, global, hyprmeta:pick`) — no process spawned.
  2. The Unix socket `$XDG_RUNTIME_DIR/hyprmeta.sock` (`toggle`, `show`,
     `show-move`, `show-move-follow`, `peek`/`peek-move`/`peek-move-follow` (show without a keyboard grab), `hide`, `ping`, `quit`)
     — what `hyprmeta pick` uses.

The current meta is derived from a monitor snapshot kept fresh by Hyprland's
event socket, so showing the picker issues no hyprctl call.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import sqlite3
import sys
import threading
import time

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GtkLayerShell", "0.1")
from gi.repository import Gdk, GLib, Gtk, GtkLayerShell  # noqa: E402

from .cli import (  # noqa: E402
    ASSETS,
    NEW_HINT,
    App,
    Config,
    Hypr,
    HyprmetaError,
    Monitor,
    Store,
    config_path,
    fuzzy_score,
    hypr_instance_dir,
    socket_path,
    state_path,
    validate_name,
)
from .agents import (  # noqa: E402
    OUR_TAGS,
    AgentTracker,
    actual_tags,
    agents_file,
    apply_tags,
    find_agent_processes,
    marks_markup,
    write_snapshot,
)
from . import layout, usage  # noqa: E402
from .codex import CodexThreads, newest_held_rollout, turn_ended_since  # noqa: E402
from .preview import PreviewSession, auto_commit_delay  # noqa: E402
from .shortcuts import GlobalShortcuts  # noqa: E402

log = logging.getLogger("hyprmeta")

SCAN_INTERVAL_MS = 2000  # full scan: new/exited agents, Codex rollouts, stop confirmation
RESCAN_DEBOUNCE_MS = 150  # after a window opens, closes or moves
SNAPSHOT_EVERY_SCANS = 5  # layout snapshot re-check every 10 s (+ after window open/close/move)
PRUNE_EVERY_S = 3600
# `hyprmeta focus`: how long the tracker may wait for the target's focus event
# (socket2 delivers it after the batch; a stalled loop can take a while)
FOCUS_GUARD_S = 2.0

NAMESPACE = "hyprmeta"
WIDTH = 560
MAX_LIST_HEIGHT = 7 * 46
SEARCH_ICON = "edit-find-symbolic"
TRASH_ICON = "user-trash-symbolic"  # on rows of metas without windows: click = delete
MARKS_GAP = 9  # px between the right-aligned marker column and the name (≈ one space)
PLUS = "＋"  # sits in the marker column of the create / new rows
# A modifier pressed this soon after the picker opened, before anything else,
# counts as part of the trigger chord: thumb key then Shift = Shift then thumb key.
CHORD_S = 0.6
SHIFT_KEYS = (Gdk.KEY_Shift_L, Gdk.KEY_Shift_R)
CTRL_KEYS = (Gdk.KEY_Control_L, Gdk.KEY_Control_R)
# The banner atop the picker says what Enter will do; the pane takes the mode's tint.
MODE_BANNERS = {
    "go": "ɢᴏ ᴛᴏ ᴍᴇᴛᴀ",
    "move": "ᴍᴏᴠᴇ ᴡɪɴᴅᴏᴡ · ʏᴏᴜ sᴛᴀʏ",
    "follow": "ᴍᴏᴠᴇ ᴡɪɴᴅᴏᴡ + ꜰᴏʟʟᴏᴡ",
}
RENAME_HINT = "ʀᴇɴᴀᴍᴇ “{}” · ᴇɴᴛᴇʀ sᴀᴠᴇs · ᴇsᴄ ɢᴏᴇs ʙᴀᴄᴋ"

# Rows that are labels, not choices (the new-name / rename hint, a rename error).
EXTRA_CSS = b"""
#hint, #hint-error { background-color: transparent; border: 1px solid transparent; padding: 4px 14px 0 14px; }
#hint #text { color: rgba(255, 255, 255, 0.55); text-shadow: none; }
#hint-error #text { color: #ff9e9e; text-shadow: none; }
#mode { padding: 0 4px 8px 4px; font-size: 12px; font-weight: bold; letter-spacing: 1px; }
#mode { color: rgba(210, 255, 225, 0.85); }
#outer-box.move { background-color: rgba(255, 196, 120, 0.24); border-color: rgba(255, 196, 120, 0.85); }
#outer-box.move #mode { color: #ffc478; }
#outer-box.move #input { border-color: rgba(255, 196, 120, 0.75); background-color: rgba(255, 196, 120, 0.14); }
#outer-box.follow { background-color: rgba(185, 160, 255, 0.24); border-color: rgba(185, 160, 255, 0.85); }
#outer-box.follow #mode { color: #c8b4ff; }
#outer-box.follow #input { border-color: rgba(185, 160, 255, 0.75); background-color: rgba(185, 160, 255, 0.14); }
#trash { background: none; border: none; box-shadow: none; padding: 0 4px; min-height: 0; }
#trash image { color: rgba(255, 255, 255, 0.45); }
#trash:hover image { color: #ff9e9e; }
"""

REFRESH_EVENTS = {
    "workspace", "workspacev2", "focusedmon", "focusedmonv2", "monitoradded",
    "monitoraddedv2", "monitorremoved", "createworkspace", "createworkspacev2",
    "destroyworkspace", "destroyworkspacev2", "moveworkspace", "moveworkspacev2",
}


def hypr_event_socket() -> str:
    path = os.path.join(hypr_instance_dir(), ".socket2.sock")
    if not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        log.info("HYPRLAND_INSTANCE_SIGNATURE unset; using newest instance %s", os.path.basename(os.path.dirname(path)))
    return path


class MonitorCache:
    """A `hyprctl -j monitors` snapshot refreshed on Hyprland events, off the show path."""

    def __init__(self, hypr: Hypr) -> None:
        self.hypr = hypr
        self.monitors: list[Monitor] = []
        self._pending = False
        self.on_refresh = None  # callable(monitors) after each refresh
        self.on_events = None  # callable(list[(event, data)]) for every batch of events
        self.lost: str | None = None  # why the event socket went away; run() then exits 1
        self._lock = threading.Lock()
        self._queued: list[tuple[str, str]] = []  # read by the thread, not yet delivered
        self.refresh()
        path = hypr_event_socket()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.connect(path)
        threading.Thread(target=self._read_events, name="hypr-events", daemon=True).start()

    def refresh(self) -> bool:
        self._pending = False
        try:
            self.monitors = self.hypr.monitors()
        except HyprmetaError as exc:
            log.warning("monitor refresh failed: %s", exc)
        if self.on_refresh is not None:
            self.on_refresh(self.monitors)
        return False  # one-shot when used as a GLib timeout

    def _read_events(self) -> None:
        """Drain the event socket on its own thread, never on the GTK loop.

        Hyprland drops a listener that falls 64 events behind ("Socket2 fd N overflowed
        event queue, removing"), and the GTK loop blocks for 5 s per hyprctl call that
        times out. During a 70 s system stall on Oct 27 2026 a spinning Codex title
        (~20 events/s) got the daemon dropped that way. Here the batches queue up in
        memory until the loop is free again.
        """
        buf = b""  # a recv() can end mid-line (or mid UTF-8 sequence)
        while True:
            try:
                data = self._sock.recv(65536)
            except OSError as exc:
                GLib.idle_add(self._lose, f"Hyprland event socket error: {exc}")
                return
            if not data:
                GLib.idle_add(self._lose, "Hyprland event socket EOF")
                return
            *lines, buf = (buf + data).split(b"\n")
            parsed = []
            for raw in lines:
                name, _, payload = raw.decode(errors="replace").partition(">>")
                parsed.append((name, payload))
            if not parsed:
                continue
            with self._lock:
                idle = not self._queued  # else a _deliver is already scheduled and takes these too
                self._queued.extend(parsed)
            if idle:
                GLib.idle_add(self._deliver, priority=GLib.PRIORITY_DEFAULT)

    def _lose(self, why: str) -> bool:
        log.error("%s; exiting with status 1 so systemd restarts us", why)
        self.lost = why
        Gtk.main_quit()
        return False

    def _deliver(self) -> bool:
        with self._lock:
            parsed, self._queued = self._queued, []
        events = {name for name, _ in parsed}
        if events & REFRESH_EVENTS and not self._pending:
            self._pending = True
            GLib.timeout_add(30, self.refresh)  # coalesce a burst into one hyprctl call
        if self.on_events is not None:
            self.on_events(parsed)
        return False  # one-shot: the reader thread schedules the next batch


class Picker:
    def __init__(self) -> None:
        self.hypr = Hypr()
        self.cache = MonitorCache(self.hypr)
        self.app: App | None = None
        self.mode = "pick"
        self.move = False
        self.follow = False  # move mode only: Enter also switches to the target
        self._shown_at = 0.0
        self._chord_open = False
        self.current: str | None = None
        self.rows: list[tuple[str, str, dict]] = []  # (name, age, agent summary)
        self._t_press: int | None = None
        self._t_receipt: int | None = None
        self._painted = True
        self.tracker: AgentTracker | None = None
        self.usage: usage.UsageTracker | None = None  # how long since each window was used
        self._sampling = False  # a usage sample is being taken on its thread
        self._tags: dict[str, set[str]] = {}
        self._scan_pending = False
        self.session: PreviewSession | None = None
        self.previewing = False  # pick mode shows the selected meta live
        self._timer_id: int | None = None  # idle auto-commit
        self._matches: list[str] = []  # metas the typed text matches, best first
        self._renaming: str | None = None  # rename mode: the meta being renamed
        self._rename_return: str | None = None  # the meta selected when rename mode began
        self._rename_error: str | None = None  # shown in place of the hint until the next edit
        self._pick_error: str | None = None  # a refused delete, atop the list until the next edit
        self._scans = 0  # successful full scans; 0 = window counts unknown (no trash buttons)
        self._snapshot_due = True
        self._layout_sig: str | None = None
        self._instance: dict | None = None
        self._pruned_at = 0.0
        self._build()
        self._setup_tracker()

    # ------------------------------------------------------------------ UI
    def _build(self) -> None:
        screen = Gdk.Screen.get_default()
        css = Gtk.CssProvider()
        css.load_from_path(str(ASSETS / "wofi.css"))
        Gtk.StyleContext.add_provider_for_screen(screen, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        extra = Gtk.CssProvider()
        extra.load_from_data(EXTRA_CSS)
        Gtk.StyleContext.add_provider_for_screen(screen, extra, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)

        win = Gtk.Window()
        self.win = win
        win.set_app_paintable(True)
        visual = screen.get_rgba_visual()
        if visual is not None:
            win.set_visual(visual)
        GtkLayerShell.init_for_window(win)
        GtkLayerShell.set_namespace(win, NAMESPACE)
        GtkLayerShell.set_layer(win, GtkLayerShell.Layer.TOP)
        GtkLayerShell.set_keyboard_mode(win, GtkLayerShell.KeyboardMode.EXCLUSIVE)
        win.set_size_request(WIDTH, -1)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.set_name("outer-box")
        self.outer = outer
        self.banner = Gtk.Label()
        self.banner.set_name("mode")
        self.banner.set_xalign(0.0)
        outer.pack_start(self.banner, False, False, 0)
        self.entry = Gtk.Entry()
        self.entry.set_name("input")
        self.entry.set_placeholder_text("meta workspace")
        self.entry.set_icon_from_icon_name(Gtk.EntryIconPosition.PRIMARY, SEARCH_ICON)
        scroll = Gtk.ScrolledWindow()
        self.scroll = scroll
        scroll.set_name("scroll")
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_propagate_natural_height(True)
        scroll.set_max_content_height(MAX_LIST_HEIGHT)
        self.list = Gtk.ListBox()
        self.list.set_name("inner-box")
        self.list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.list.set_activate_on_single_click(True)
        # Nothing holds keyboard focus until you type: GTK 3 hides an entry's
        # placeholder while it is focused, and the list needs no focus ring.
        self.list.set_can_focus(False)
        self.list.connect("row-activated", lambda lb, row: self._activate())
        self.list.connect("row-selected", lambda lb, row: self._on_selection())
        scroll.add(self.list)
        outer.pack_start(self.entry, False, False, 0)
        outer.pack_start(scroll, True, True, 0)
        win.add(outer)

        self.entry.connect("changed", self._on_changed)
        win.connect("key-press-event", self._on_key)
        win.connect("draw", self._on_draw)
        win.connect("delete-event", lambda *a: self.cancel() or True)
        outer.show_all()
        win.realize()  # build the surface now, not on the first keypress

    def _row(self, css_name: str, text: str, markup: bool = False, marks: str | None = None,
             trash: bool = False, **meta: object) -> Gtk.ListBoxRow:
        """A list row. `marks` (Pango) goes in a right-aligned column LEFT of the text,
        sized by one SizeGroup per populate: each row's markers sit right against its
        own name and the names still line up, whatever the glyph widths. `trash` adds
        a delete button at the right end (rows with marks only)."""
        row = Gtk.ListBoxRow()
        row.set_name(css_name)
        label = Gtk.Label()
        if markup:
            label.set_markup(text)
        else:
            label.set_text(text)
        label.set_name("text")
        label.set_xalign(0.0)
        if marks is None:
            row.add(label)
        else:
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=MARKS_GAP)
            marks_label = Gtk.Label()
            marks_label.set_markup(marks)
            marks_label.set_name("text")
            marks_label.set_xalign(1.0)
            self._marks_group.add_widget(marks_label)
            box.pack_start(marks_label, False, False, 0)
            box.pack_start(label, True, True, 0)
            if trash:
                button = Gtk.Button.new_from_icon_name(TRASH_ICON, Gtk.IconSize.MENU)
                button.set_name("trash")
                button.set_can_focus(False)  # keys stay with the window handler / entry
                button.connect("clicked", lambda b: self._delete(str(meta["name"])))
                box.pack_end(button, False, False, 0)
            row.add(box)
        row.meta = meta  # type: ignore[attr-defined]
        if css_name in ("hint", "hint-error"):
            row.set_selectable(False)
            row.set_activatable(False)
        return row

    def _populate(self, query: str, select: str | None = None) -> None:
        """Rebuild the list for `query`; select meta `select` if listed, else the best match.

        An empty query selects nothing (user decision, Oct 22 2026): the picker
        opens on no meta, so nothing is previewed until you type or press an arrow.
        """
        for child in self.list.get_children():
            self.list.remove(child)
        self._marks_group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        if self.mode == "new":
            self.list.add(self._row("hint", NEW_HINT))
        elif self.mode == "rename":
            if self._rename_error is not None:
                self.list.add(self._row("hint-error", self._rename_error))
            else:
                self.list.add(self._row("hint", RENAME_HINT.format(self._renaming)))
        else:
            if self._pick_error is not None:
                self.list.add(self._row("hint-error", self._pick_error))
            width = max((len(n) for n, _, _ in self.rows), default=0) + 3
            scored = []
            for i, (name, age, summary) in enumerate(self.rows):
                score = fuzzy_score(query, name) if query else 0.0
                if score is not None:
                    scored.append((-score, i, name, age, summary))
            scored.sort()
            self._matches = [name for _, _, name, _, _ in scored]
            for _, _, name, age, summary in scored:
                # Only a meta the last scan saw with 0 windows; a missing count = no button.
                empty = self._scans > 0 and summary.get("windows") == 0
                self.list.add(self._row("entry", f"{name:<{width}}{age}", marks=marks_markup(summary),
                                        trash=empty, name=name))
            q = query.strip()
            if q and not scored:  # nothing matches: Enter creates a meta with this name
                self.list.add(self._row("entry", f"create “{q}”", marks=PLUS, create=q))
            self.list.add(self._row("entry", "new meta workspace", marks=PLUS, new=True))
        self.list.show_all()
        target = next(
            (r for r in self.list.get_children() if select is not None and r.meta.get("name") == select),
            None,
        )
        if target is None and query.strip():
            target = self.list.get_row_at_index(0)
        if target is not None and target.get_selectable():
            self.list.select_row(target)
        # Layer-shell windows are sized from their MINIMUM height, so make the
        # list's natural height (capped) the minimum, then let the window shrink
        # or grow to it.
        natural = self.list.get_preferred_height()[1]
        self.scroll.set_min_content_height(min(natural, MAX_LIST_HEIGHT))
        self.win.resize(WIDTH, 1)

    # ------------------------------------------------------------- show/hide
    def show(
        self, move: bool = False, t_press: int | None = None, preview: bool = True, follow: bool = False
    ) -> None:
        self._t_press = t_press
        self._t_receipt = time.monotonic_ns()
        self._painted = False
        try:
            self.app = App(self.hypr, Config.load(config_path()), Store.load(state_path()), state_path())
        except HyprmetaError as exc:
            log.error("cannot open picker: %s", exc)
            return
        mons = self.cache.monitors
        on_grid = len(mons) == len(self.app.cfg.base)
        offset = self.app.current_offset(mons) if on_grid else None
        self.current = self.app.store.name_for_offset(offset) if offset is not None else None
        now = time.time()
        summary = self.tracker.meta_summary() if self.tracker is not None else {}
        self.rows = [
            (n, self.app.age_label(n, now), summary.get(n, {}))
            for n in self.app.store.ordered()
            if n != self.current
        ]
        # The window focused right now is the one Alt+Enter moves (the tracker
        # follows focus events, so this costs no hyprctl call on the show path).
        origin_window = self.tracker.focused if self.tracker is not None else None
        self.session = PreviewSession(self.app, mons, origin_window)
        # Live preview only when choosing where to GO: in move mode an idle
        # auto-commit would move a window somewhere by accident.
        self.previewing = preview and not move and on_grid
        self.mode = "pick"
        self.move = move
        self.follow = move and follow
        self._shown_at = time.monotonic()
        self._chord_open = True  # until CHORD_S passes or any other key/selection
        self._show_mode()
        self._pick_error = None
        self._reset_entry()
        self._populate("")
        self.win.show()
        self.win.set_focus(None)  # placeholder stays visible until the first keystroke
        GLib.idle_add(self._after_show)  # preview after the first paint, not before it

    def _mode_key(self) -> str:
        return "follow" if self.follow else "move" if self.move else "go"

    def _show_mode(self) -> None:
        """Banner text + pane tint for the current mode (pick / move / move+follow)."""
        key = self._mode_key()
        self.banner.set_text(MODE_BANNERS[key])
        ctx = self.outer.get_style_context()
        for cls in ("move", "follow"):
            (ctx.add_class if cls == key else ctx.remove_class)(cls)
        if self.mode == "pick" and not self.entry.get_text():
            self._reset_entry()

    def _upgrade_mode(self, follow: bool) -> None:
        """A modifier completed the trigger chord AFTER the thumb key: switch to
        move (Shift) or move+follow (Ctrl). Only ever upward, never back to pick."""
        if follow and self.follow or not follow and self.move:
            return
        self.move = True
        self.follow = self.follow or follow
        # Move mode never previews (an idle auto-commit must not move a window);
        # the chord window closes before any selection, so nothing is shown yet.
        self.previewing = False
        self._disarm_timer()
        log.info("trigger chord: modifier after the key -> %s", self._mode_key())
        self._show_mode()

    def _chord_modifier(self, key: int) -> bool:
        """True if `key` is a Shift/Ctrl press that belongs to the trigger chord."""
        if not self._chord_open:
            return False
        if time.monotonic() - self._shown_at > CHORD_S or self.entry.get_text() or self.list.get_selected_row():
            self._chord_open = False
            return False
        if key in SHIFT_KEYS:
            self._upgrade_mode(follow=False)
            return True
        if key in CTRL_KEYS:
            self._upgrade_mode(follow=True)
            return True
        self._chord_open = False  # any other key ends the chord
        return False

    def _after_show(self) -> bool:
        # Where the cursor is in the meta you are leaving: a committed switch
        # saves it, and switching back puts the cursor there again. Read after
        # the first paint (a preview leaves the cursor put, so typing first is fine).
        if self.app is not None:
            try:
                self.app.leave(self.current, self.app.hypr.cursor())
            except HyprmetaError as exc:
                log.error("cannot read the cursor position: %s", exc)
        return False

    def _reset_entry(self) -> None:
        """The empty search field of the list (pick mode)."""
        if self.move:
            placeholder = "move window to meta workspace" + (" and follow" if self.follow else "")
        else:
            placeholder = "meta workspace"
        self.entry.set_placeholder_text(placeholder)
        self.entry.set_icon_from_icon_name(Gtk.EntryIconPosition.PRIMARY, SEARCH_ICON)
        self.entry.set_text("")

    def hide(self) -> None:
        """Unmap only. Closing WITHOUT a choice goes through cancel()."""
        self._disarm_timer()
        self.win.hide()
        self.mode = "pick"
        self._renaming = None
        # a peek() dropped the keyboard grab; every real show must have it back
        GtkLayerShell.set_keyboard_mode(self.win, GtkLayerShell.KeyboardMode.EXCLUSIVE)

    def peek(self, move: bool = False, follow: bool = False) -> None:
        """Show WITHOUT taking the keyboard and without previewing — for screenshots
        and tests. A normal show grabs the keyboard exclusively, so an automated
        screenshot swallows whatever the user is typing (it happened), and a
        preview would switch the user's workspaces."""
        GtkLayerShell.set_keyboard_mode(self.win, GtkLayerShell.KeyboardMode.NONE)
        self.show(move=move, preview=False, follow=follow)

    def toggle(self, move: bool = False, t_press: int | None = None, follow: bool = False) -> None:
        if self.win.get_visible():
            self.cancel()  # pressing the trigger again = close without choosing
        else:
            self.show(move, t_press, follow=follow)

    def cancel(self) -> None:
        """Close without choosing: every monitor goes back to what it showed.

        Restore FIRST, while the picker still holds the keyboard (Hyprland refuses
        window focus meanwhile), then close — so the original window is visible
        again and gets focus back, and no previewed window ever counts as seen.
        """
        self._disarm_timer()
        if self.session is not None:
            try:
                self.session.cancel()
            except HyprmetaError as exc:
                log.error("cannot restore the workspaces: %s", exc)
        self.hide()

    def _commit(self, name: str) -> None:
        """Make `name` the real switch (recorded as opened) and close.

        Commit FIRST, while the picker still holds the keyboard: the commit puts
        the cursor back where you left `name` (focus is refused meanwhile), so
        closing then focuses the window under it — the one you were in — and no
        window under the old cursor spot gets focused (= marked seen) on the way.
        """
        session, app = self.session, self.app
        assert app is not None
        self._run(lambda: session.commit(name) if session is not None else app.switch(name))

    # ------------------------------------------------------------ preview
    def _selected_meta(self) -> str | None:
        row = self.list.get_selected_row()
        meta = getattr(row, "meta", None) if row is not None else None
        return str(meta["name"]) if meta and "name" in meta else None

    def _on_selection(self) -> None:
        """The selection moved: show that meta on every monitor right away."""
        if not (self.previewing and self.mode == "pick" and self.session and self.win.get_visible()):
            return
        name = self._selected_meta()
        if name is None:
            return  # the create / new rows: keep showing the last preview
        try:
            self.session.preview(name)
        except HyprmetaError as exc:
            log.error("preview of %s failed: %s", name, exc)

    def _arm_timer(self) -> None:
        """(Re)start the auto-commit for the input so far (`auto_commit_delay`) —
        on every key and on every text change."""
        self._disarm_timer()
        if not (self.previewing and self.mode == "pick" and self.app is not None):
            return
        delay = auto_commit_delay(self.app.cfg, self.entry.get_text(), self._matches)
        if delay > 0:
            self._timer_id = GLib.timeout_add(int(delay * 1000), self._on_idle)

    def _disarm_timer(self) -> None:
        if self._timer_id is not None:
            GLib.source_remove(self._timer_id)
            self._timer_id = None

    def _on_idle(self) -> bool:
        """No input for unique_commit_s: the previewed meta becomes the real switch.

        Only when an existing meta is selected. If the typed text matches none
        (the `create` row: a new name, or a typo) the picker stays open.
        """
        self._timer_id = None  # this source is finishing; never source_remove it
        if self.win.get_visible() and self.mode == "pick":
            name = self._selected_meta()
            if name is not None:
                self._commit(name)
        return False

    # ------------------------------------------------------------- agents
    def _setup_tracker(self) -> None:
        try:
            cfg = Config.load(config_path())
        except HyprmetaError as exc:
            log.warning("agent tracking off: %s", exc)
            return
        store = Store.load(state_path())
        self._codex_threads = CodexThreads()
        self.tracker = AgentTracker(cfg.base, store.metas, turn_ended=self._codex_turn_ended)
        try:
            previous = json.loads(agents_file().read_text())
        except FileNotFoundError:
            previous = None
        except (OSError, ValueError) as exc:
            log.warning("ignoring unreadable agent snapshot %s: %s", agents_file(), exc)
            previous = None
        if cfg.stale_after_h > 0:
            try:
                known = usage.load(usage.usage_file())
            except (OSError, ValueError) as exc:
                log.warning("ignoring unreadable window ages %s: %s", usage.usage_file(), exc)
                known = None
            self.usage = usage.UsageTracker(cfg.stale_after_h * 3600, cfg.stale_full_h * 3600, known)
        self._full_scan(restore=previous)
        if self.usage is not None:
            self._sample_usage()
            GLib.timeout_add_seconds(usage.SAMPLE_INTERVAL_S, self._sample_usage)
        self.cache.on_events = self._on_hypr_events
        self.cache.on_refresh = self._on_monitors
        self._on_monitors(self.cache.monitors)
        GLib.timeout_add(SCAN_INTERVAL_MS, self._periodic_scan)
        log.info("agent tracking on: %d windows, %s", len(self.tracker.windows), agents_file())

    def focus_window(self, address: str) -> str:
        """`hyprmeta focus ADDRESS`: the window's meta on every monitor, then the window.
        Each monitor's workspace switch focuses a window on the way; the guard keeps
        that from counting as having looked at it (it would clear a finished mark)."""
        if self.win.get_visible():
            return "error: the picker is open"
        if self.tracker is not None:
            self.tracker.guard_focus(address, time.time() + FOCUS_GUARD_S)
        try:
            app = App(self.hypr, Config.load(config_path()), Store.load(state_path()), state_path())
            name = app.focus_window(address)
        except HyprmetaError as exc:
            if self.tracker is not None:
                self.tracker.guard = None
            return f"error: {exc}"
        return f"ok {name or ''}".strip()

    def _codex_turn_ended(self, pids: list[int], title: str, since: float) -> bool | None:
        """The tracker's TurnEnded: Codex's own record of the thread's last turn end.
        The title names the thread; a TUI running its own threads holds the rollout."""
        try:
            hit = self._codex_threads.find(title)
            rollout = hit[1] if hit else newest_held_rollout(pids)
            return None if rollout is None else turn_ended_since(rollout, since)
        except (OSError, sqlite3.Error, ValueError) as exc:
            log.warning("codex turn check failed for %r: %s", title[:60], exc)
            return None

    def _on_monitors(self, monitors) -> None:  # noqa: ANN001
        """Keep meta names and the current meta (display only) in sync; publish when
        either changed (a rename or create shows up in waybar at once)."""
        if self.tracker is None:
            return
        before = self.tracker.visible_state()
        store = Store.load(state_path())
        self.tracker.set_metas(store.metas)
        try:
            cfg = Config.load(config_path())
            app = App(self.hypr, cfg, store, state_path())
            offset = app.current_offset(monitors) if len(monitors) == len(cfg.base) else None
        except HyprmetaError:
            offset = None
        name = store.name_for_offset(offset) if offset is not None else None
        if name != self.tracker.current_meta:
            self.tracker.set_current_meta(name)
        if self.tracker.visible_state() != before:
            self._publish(write=True)

    def _on_hypr_events(self, events) -> None:  # noqa: ANN001
        """Fast paths: focus and title changes need neither hyprctl nor /proc."""
        if self.tracker is None:
            return
        now = time.time()
        before = self.tracker.visible_state()
        rescan = False
        for name, payload in events:
            if name == "activewindowv2":
                addr = payload.strip()
                self.tracker.focus(f"0x{addr}" if addr else None, now)
                if self.usage is not None:
                    self.usage.focus(self.tracker.focused, now)
            elif name == "windowtitlev2":
                addr, _, title = payload.partition(",")
                self.tracker.set_title(f"0x{addr.strip()}", title, now)
                if self.usage is not None:
                    self.usage.changed(f"0x{addr.strip()}", now)
            elif name in ("openwindow", "closewindow", "movewindowv2"):
                rescan = True
        if self.tracker.visible_state() != before or self.tracker.events:
            self._publish(write=True)
        if rescan:
            self._request_scan()

    def _request_scan(self) -> None:
        self._snapshot_due = True  # a window opened, closed or moved: the layout changed
        if not self._scan_pending:
            self._scan_pending = True
            GLib.timeout_add(RESCAN_DEBOUNCE_MS, self._scan_once)

    def _scan_once(self) -> bool:
        """Debounced one-shot scan. Returns False so GLib drops the timer —
        a callback returning True REPEATS, which once saturated the main loop."""
        self._scan_pending = False
        self._full_scan()
        return False

    def _periodic_scan(self) -> bool:
        self._full_scan()
        return True  # keep repeating every SCAN_INTERVAL_MS

    def _full_scan(self, restore: dict | None = None) -> None:
        """Rebuild windows/agents from hyprctl clients + /proc; reconcile tags with the compositor."""
        if self.tracker is None:
            return
        try:
            clients = self.hypr.clients()
        except (HyprmetaError, ValueError) as exc:
            log.warning("clients scan failed: %s", exc)
            return
        before = self.tracker.visible_state()
        self.tracker.update(clients, find_agent_processes(), time.time())
        if restore is not None:
            self.tracker.restore(restore)
        if self.usage is not None:
            self.usage.update(clients, self.tracker.focused, time.time())
        # Diff against the tags Hyprland really has, so a restart or a stray
        # manual tag can never leave a stale border behind.
        self._tags = actual_tags(clients, OUR_TAGS | frozenset(usage.STALE_TAGS))
        self._publish(write=restore is not None or self.tracker.visible_state() != before)
        self._scans += 1
        if self._snapshot_due or self._scans % SNAPSHOT_EVERY_SCANS == 0:
            self._save_layout(clients)

    def _sample_usage(self) -> bool:
        """Every SAMPLE_INTERVAL_S: see which windows' content changed. /proc and the
        captures run on a thread; a stalled compositor must not stall the picker."""
        if self._sampling:
            log.warning("window usage: the previous sample is still running, skipping this one")
            return True
        try:
            clients = self.hypr.clients()
            visible = {m.active_ws for m in self.hypr.monitors()}
        except (HyprmetaError, ValueError) as exc:
            log.warning("window usage sample failed: %s", exc)
            return True
        self._sampling = True

        def work() -> None:
            samples, errors = {}, []
            try:
                samples, errors = usage.sample(clients, visible)
            except Exception as exc:  # noqa: BLE001 - reported; `_sampling` must be reset
                errors = [f"{type(exc).__name__}: {exc}"]
            GLib.idle_add(self._on_usage_sample, clients, samples, errors)

        threading.Thread(target=work, name="usage-sample", daemon=True).start()
        return True  # keep repeating

    def _on_usage_sample(self, clients: list[dict], samples: dict, errors: list[str]) -> bool:
        assert self.usage is not None and self.tracker is not None
        self._sampling = False
        for line in errors:
            log.warning("window usage: %s", line)
        self.usage.feed(samples, time.time())
        if samples:
            order = {str(c["address"]): int(c.get("focusHistoryID", 0)) for c in clients}
            finished = {a: w.finish_ts for a, w in self.tracker.windows.items()}
            if self.usage.estimate(samples, order, finished):
                log.info("window usage: first run, estimated the age of %d windows", len(self.usage.windows))
            try:
                write_snapshot(usage.usage_file(), self.usage.snapshot())
            except OSError as exc:
                log.warning("cannot write %s: %s", usage.usage_file(), exc)
        self._publish(write=False)
        return False  # one-shot idle callback

    def _tags_wanted(self) -> dict[str, set[str]]:
        """An agent's state (unread, working) wins over the window's age."""
        assert self.tracker is not None
        wanted = self.tracker.tags_wanted()
        if self.usage is not None:
            for addr, tag in self.usage.tags(time.time()).items():
                if addr in wanted and not wanted[addr]:
                    wanted[addr] = {tag}
        return wanted

    def _save_layout(self, clients: list[dict]) -> None:
        """Keep ~/.local/state/hyprmeta/layouts current: written only when the layout
        or what a terminal runs changed (titles and spinner frames do not count)."""
        self._snapshot_due = False
        try:
            if self._instance is None:
                self._instance = layout.current_instance(self.hypr)
            snap = layout.take_snapshot(self.hypr, clients=clients, instance=self._instance)
            sig = layout.signature(snap)
            if sig != self._layout_sig:
                layout.save(snap)
                self._layout_sig = sig
            if time.time() - self._pruned_at > PRUNE_EVERY_S:
                layout.prune()
                self._pruned_at = time.time()
        except (HyprmetaError, OSError, ValueError) as exc:
            log.warning("layout snapshot failed: %s", exc)

    def _publish(self, write: bool) -> None:
        assert self.tracker is not None
        # A stamp (or an ignored flicker) disarms an agent even when nothing visible changes
        # (its window was marked already): persist that, or the next daemon start restores
        # the stale `armed` and stamps the window again at its own start time.
        write = write or bool(self.tracker.events)
        for line in self.tracker.events:
            log.info("%s", line)  # "finished: …" or "ignored: …" (agents.py)
        self.tracker.events.clear()
        if write:
            try:
                write_snapshot(agents_file(), self.tracker.snapshot(time.time()))
            except OSError as exc:
                log.warning("cannot write %s: %s", agents_file(), exc)
        try:
            self._tags = apply_tags(self.hypr, self._tags_wanted(), self._tags)
        except HyprmetaError as exc:
            log.warning("tagwindow failed: %s", exc)

    def _enter_new_mode(self) -> None:
        self._disarm_timer()  # naming a new meta never auto-closes
        self.mode = "new"
        self.entry.set_icon_from_icon_name(Gtk.EntryIconPosition.PRIMARY, None)
        self.entry.set_placeholder_text("＋ name for the new meta workspace")
        self.entry.set_text("")
        self._populate("")
        self.win.set_focus(None)

    # --------------------------------------------------------------- rename
    def _enter_rename_mode(self, name: str) -> None:
        """Edit meta `name`'s name in the entry: typing replaces it, arrows edit it."""
        self._disarm_timer()  # renaming never auto-closes
        if self.previewing and self.session is not None:
            try:
                self.session.preview(name)  # show the desk being named (the selected one already is)
            except HyprmetaError as exc:
                log.error("preview of %s failed: %s", name, exc)
        self._rename_return = self._selected_meta()
        self._renaming = name
        self._rename_error = None
        self.mode = "rename"
        self.entry.set_icon_from_icon_name(Gtk.EntryIconPosition.PRIMARY, None)
        self.entry.set_placeholder_text("new name")
        self.entry.set_text(name)
        self._populate(name)  # set_text emits nothing when the text already was `name`
        self.entry.grab_focus_without_selecting()
        self.entry.select_region(0, -1)

    def _rename(self) -> None:
        """Enter in rename mode: save the new name, or show why it was refused."""
        assert self.app is not None and self._renaming is not None
        old = self._renaming
        try:
            new = self.app.rename(old, self.entry.get_text())
        except HyprmetaError as exc:
            self._rename_error = str(exc)  # stays in rename mode; the next edit clears it
            self._populate(self.entry.get_text())
            return
        if new != old:
            log.info("renamed meta %r to %r", old, new)
            self.rows = [(new if n == old else n, age, summary) for n, age, summary in self.rows]
            if self.current == old:
                self.current = new
            if self.session is not None:
                self.session.renamed(old, new)
            if self._rename_return == old:
                self._rename_return = new
            self._on_monitors(self.cache.monitors)  # agent tracking + waybar: the new name now
        self._leave_rename()

    def _leave_rename(self) -> None:
        """Back to the list, with the meta selected that was selected before."""
        # Clear the text while still in rename mode: that repopulates only the
        # hint, so no list row gets selected (= previewed) on the way back.
        self._reset_entry()
        self.mode = "pick"
        self._renaming = None
        self._rename_error = None
        self._populate("", select=self._rename_return)
        self.win.set_focus(None)

    # --------------------------------------------------------------- delete
    def _delete(self, name: str) -> None:
        """The trash button of an empty meta: forget it (windows were checked live)
        and redraw the list, keeping the selection unless it was this meta."""
        assert self.app is not None
        selected = self._selected_meta()
        try:
            self.app.remove_empty(name)
        except HyprmetaError as exc:
            self._pick_error = str(exc)  # e.g. a window landed there since the last scan
            self._populate(self.entry.get_text(), select=selected)
            return
        log.info("deleted empty meta %r", name)
        self.rows = [r for r in self.rows if r[0] != name]
        self._populate(self.entry.get_text(), select=selected if selected != name else None)
        self._on_monitors(self.cache.monitors)  # agent tracking + waybar drop the name now
        if self.session is not None:
            try:
                self.session.removed(name)  # it was previewed: back to the origin view
            except HyprmetaError as exc:
                log.error("cannot restore the workspaces: %s", exc)

    # ---------------------------------------------------------------- input
    def _on_changed(self, entry: Gtk.Entry) -> None:
        self._rename_error = None
        self._pick_error = None
        self._populate(entry.get_text())
        self._arm_timer()

    def _on_key(self, widget: Gtk.Widget, event: Gdk.EventKey) -> bool:
        key = event.keyval
        state = event.state
        if self.mode == "rename":
            if key == Gdk.KEY_Escape:
                self._leave_rename()
            elif key in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
                self._rename()
            elif key not in (Gdk.KEY_Down, Gdk.KEY_Tab, Gdk.KEY_ISO_Left_Tab, Gdk.KEY_Up):
                return False  # editing keys go to the entry; Tab must not move focus out of it
            return True
        if self.mode == "pick" and self._chord_modifier(key):
            return True
        if self.mode == "pick":
            # Any key restarts the pause before a unique match opens; text keys
            # re-arm again on `changed`.
            self._arm_timer()
            ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
            if key == Gdk.KEY_F2 or (ctrl and key in (Gdk.KEY_r, Gdk.KEY_R)):
                # F2 / Ctrl+R renames the selected meta; with Shift the one you are
                # on (the list leaves it out, so it cannot be selected).
                current = bool(state & Gdk.ModifierType.SHIFT_MASK)
                name = self.current if current else self._selected_meta()
                if name is not None:
                    self._enter_rename_mode(name)
                elif current:
                    log.info("rename: no current meta (monitors off-grid or the offset is unnamed)")
                else:
                    log.info("rename: no meta selected")
                return True
        if key == Gdk.KEY_Escape:
            self.cancel()
            return True
        if key in (Gdk.KEY_Down, Gdk.KEY_Tab, Gdk.KEY_ISO_Left_Tab, Gdk.KEY_Up):
            self._move_selection(-1 if key in (Gdk.KEY_Up, Gdk.KEY_ISO_Left_Tab) else 1)
            return True
        if key in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self._activate(
                move=bool(state & Gdk.ModifierType.MOD1_MASK),
                follow=bool(state & Gdk.ModifierType.SHIFT_MASK),
            )
            return True
        # Anything else is typing: hand focus to the entry and let GTK deliver
        # this same event to it.
        if not self.entry.has_focus():
            self.entry.grab_focus_without_selecting()
        return False

    def _move_selection(self, delta: int) -> None:
        rows = [r for r in self.list.get_children() if r.get_selectable()]
        if not rows:
            return
        current = self.list.get_selected_row()
        # Nothing selected (the picker opens that way): Down = first row, Up = last.
        i = rows.index(current) if current in rows else (-1 if delta > 0 else 0)
        self.list.select_row(rows[(i + delta) % len(rows)])

    def _activate(self, move: bool = False, follow: bool = False) -> None:
        assert self.app is not None
        app = self.app
        if self.mode == "new":
            name = self.entry.get_text().strip()
            if not name:
                return
            self._run(lambda: (app.create(validate_name(name), None), app.switch(name)))
            return
        row = self.list.get_selected_row()
        if row is None:
            return
        meta = row.meta  # type: ignore[attr-defined]
        if meta.get("new"):
            self._enter_new_mode()
            return
        move = move or self.move
        follow = follow or self.follow
        if "create" in meta:
            name = str(meta["create"])
            self._run(lambda: (app.create(validate_name(name), None), self._go(name, move, follow)))
        elif move:
            self._move(str(meta["name"]), follow)
        else:
            self._commit(str(meta["name"]))

    def _move(self, name: str, follow: bool) -> None:
        """Move the window that was focused when the picker opened.

        Without follow you stay where you were: restore the view first (before
        closing, see cancel), then send the window away. With follow the preview
        already shows the target, so close and move it there.
        """
        self._disarm_timer()
        session = self.session
        address = session.origin_window if session is not None else None
        try:
            if session is not None and not follow:
                session.cancel()
            self.hide()
            assert self.app is not None
            self.app.move_window(name, follow=follow, address=address)
        except HyprmetaError as exc:
            self.hide()
            log.error("%s", exc)

    def _go(self, name: str, move: bool, follow: bool) -> None:
        assert self.app is not None
        if move:
            address = self.session.origin_window if self.session is not None else None
            self.app.move_window(name, follow=follow, address=address)
        else:
            self.app.switch(name)

    def _run(self, fn) -> None:  # noqa: ANN001
        """Do the work while the picker still holds the keyboard, THEN close.

        Hyprland refuses window focus while the picker is open, so the switch
        lands without any window getting focus on the way (a previewed window
        focused in passing would count as seen); closing then focuses the window
        under the cursor on the destination.
        """
        self._disarm_timer()
        try:
            fn()
        except HyprmetaError as exc:
            log.error("%s", exc)
        finally:
            self.hide()

    # --------------------------------------------------------------- timing
    def _on_draw(self, widget: Gtk.Widget, cr) -> bool:  # noqa: ANN001
        if not self._painted and self._t_receipt is not None:
            self._painted = True
            now = time.monotonic_ns()
            parts = [f"receipt→draw {(now - self._t_receipt) / 1e6:.1f} ms"]
            if self._t_press is not None and 0 < now - self._t_press < 5_000_000_000:
                parts.insert(0, f"keypress→draw {(now - self._t_press) / 1e6:.1f} ms")
            log.info("picker shown: %s", ", ".join(parts))
        return False


class CommandServer:
    def __init__(self, picker: Picker) -> None:
        self.picker = picker
        path = socket_path()
        if os.path.exists(path):
            os.unlink(path)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path)
        self.sock.listen(4)
        self.sock.setblocking(False)
        GLib.io_add_watch(self.sock.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN, self._accept)

    def _accept(self, fd: int, cond: GLib.IOCondition) -> bool:
        try:
            conn, _ = self.sock.accept()
        except BlockingIOError:
            return True
        with conn:
            try:
                cmd = conn.recv(256).decode(errors="replace").strip()
                reply = self.handle(cmd)
                conn.sendall(reply.encode() + b"\n")
            except OSError as exc:
                log.warning("socket client error: %s", exc)
        return True

    def handle(self, cmd: str) -> str:
        p = self.picker
        if cmd == "toggle":
            p.toggle()
        elif cmd == "show":
            p.show()
        elif cmd == "show-move":
            p.show(move=True)
        elif cmd == "show-move-follow":
            p.show(move=True, follow=True)
        elif cmd in ("peek", "peek-move", "peek-move-follow"):
            p.peek(move=cmd != "peek", follow=cmd == "peek-move-follow")
        elif cmd == "hide":
            p.cancel()  # close without choosing: previews are undone
        elif cmd == "ping":
            return "pong"
        elif cmd.startswith("focus "):
            return p.focus_window(cmd[len("focus "):].strip())
        elif cmd == "quit":
            GLib.idle_add(Gtk.main_quit)
        else:
            return f"unknown command {cmd!r}"
        return "ok"


def already_running() -> bool:
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(0.5)
        s.connect(socket_path())
        s.sendall(b"ping")
        alive = s.recv(16).strip() == b"pong"
        s.close()
        return alive
    except (OSError, socket.timeout):
        return False


def run() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    if already_running():
        print("hyprmeta: a daemon is already running (socket answered)", file=sys.stderr)
        return 1
    Gtk.init([])
    try:
        picker = Picker()
    except HyprmetaError as exc:
        print(f"hyprmeta: {exc}", file=sys.stderr)
        return 1
    CommandServer(picker)
    shortcuts = GlobalShortcuts(
        {
            "pick": ("Open the hyprmeta meta-workspace picker", "Super+Space"),
            "pick-move": ("Move the focused window to a meta workspace", "Super+Shift+Space"),
            "pick-move-follow": ("Move the focused window to a meta workspace and go there", ""),
        },
        on_pressed=lambda sid, ts: GLib.idle_add(
            picker.toggle, sid in ("pick-move", "pick-move-follow"), ts, sid == "pick-move-follow"
        ),
    )
    try:
        shortcuts.start()
    except RuntimeError as exc:
        print(f"hyprmeta: {exc}", file=sys.stderr)
        return 1
    log.info("ready: global shortcuts hyprmeta:pick / pick-move / pick-move-follow, socket %s", socket_path())
    Gtk.main()
    # Restart=on-failure ignores a clean exit: a lost event socket must not look like `quit`.
    return 1 if picker.cache.lost else 0
