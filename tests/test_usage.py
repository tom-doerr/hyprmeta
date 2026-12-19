import os
import pty
import subprocess

import pytest

from hyprmeta import usage as us
from hyprmeta.agents import actual_tags
from hyprmeta.layout import GHOSTTY, children_map
from hyprmeta.usage import LEVELS, Sample, UsageTracker, stale_level

H = 3600.0
T0 = 1_000_000.0


def client(addr, pid=1, cls=GHOSTTY, ws=4, **kw):
    return {"address": addr, "pid": pid, "class": cls, "workspace": {"id": ws},
            "at": [0, 0], "size": [400, 300], **kw}


def tracker(*addrs, known=None, focused=None):
    t = UsageTracker(4 * H, 168 * H, known if known is not None else {})
    t.update([client(a) for a in addrs], focused, T0)
    return t


def test_level_rises_gradually_and_ends_at_full():
    assert stale_level(4 * H - 1, 4 * H, 168 * H) == 0
    assert stale_level(4 * H, 4 * H, 168 * H) == 1
    assert stale_level(168 * H, 4 * H, 168 * H) == LEVELS
    levels = [stale_level(h * H, 4 * H, 168 * H) for h in range(1, 400)]
    assert levels == sorted(levels) and set(levels) == set(range(LEVELS + 1))
    assert stale_level(1e9, 0, 168 * H) == 0  # 0 = off


def test_unused_window_gets_a_tag_and_held_focus_removes_it():
    t = tracker("0xa", "0xb", focused="0xb")
    now = T0 + 200 * H
    t.update([client("0xa"), client("0xb")], "0xb", now)
    assert t.tags(now) == {"0xa": f"stale-{LEVELS}"}
    t.focus("0xa", now)
    assert "0xa" in t.tags(now + 1)
    t.update([client("0xa"), client("0xb")], "0xa", now + us.DWELL_S)
    assert t.tags(now + us.DWELL_S) == {}


def test_focus_in_passing_is_not_use():
    t = tracker("0xa", "0xb")
    t.focus("0xa", T0 + 10 * H)
    t.focus("0xb", T0 + 10 * H + 1)
    assert t.windows["0xa"].last_used == T0


def test_lone_redraw_is_not_use_but_ongoing_output_is():
    t = tracker("0xa")
    t.feed({"0xa": Sample(pty_mtime=T0 + 10 * H)}, T0 + 10 * H)
    t.feed({"0xa": Sample(pty_mtime=T0 + 10 * H + 8)}, T0 + 10 * H + 60)
    t.feed({"0xa": Sample(pty_mtime=T0 + 20 * H)}, T0 + 20 * H)  # another lone one, hours later
    assert t.windows["0xa"].last_used == T0
    t.feed({"0xa": Sample(pty_mtime=T0 + 20 * H + 60)}, T0 + 20 * H + 60)
    assert t.windows["0xa"].last_used == T0 + 20 * H + 60


def test_unchanged_samples_are_not_use():
    t = tracker("0xa", "0xb")
    for i in range(1, 600):
        now = T0 + i * 60
        t.feed({"0xa": Sample(pty_mtime=T0 + 1), "0xb": Sample(pixels="same")}, now)
    assert set(t.tags(now)) == {"0xa", "0xb"}


def test_changing_pixels_are_use():
    t = tracker("0xa")
    for i in range(4):
        t.feed({"0xa": Sample(pixels=str(i))}, T0 + 10 * H + i * 60)
    assert t.windows["0xa"].last_used == T0 + 10 * H + 180


def test_ages_survive_a_restart_but_not_an_address_reuse():
    t = tracker("0xa", "0xb")
    again = UsageTracker(4 * H, 168 * H, t.snapshot())
    again.update([client("0xa"), client("0xb", pid=2)], None, T0 + 10 * H)
    assert again.windows["0xa"].last_used == T0
    assert again.windows["0xb"].last_used == T0 + 10 * H
    assert not again.estimate({}, {}, {})


def test_first_run_estimates_ages():
    t = UsageTracker(4 * H, 168 * H, None)
    t.update([client("0xa"), client("0xb"), client("0xc", cls="mpv"), client("0xf")], "0xf", T0)
    samples = {"0xa": Sample(T0, T0 - 50 * H), "0xb": Sample(T0, T0 - 90 * H), "0xf": Sample(T0, T0 - 70 * H)}
    assert t.estimate(samples, {"0xf": 0, "0xa": 1, "0xc": 2, "0xb": 3}, {"0xb": T0 - 20 * H})
    assert t.windows["0xa"].last_used == T0 - 50 * H
    assert t.windows["0xb"].last_used == T0 - 20 * H  # its agent finished later than the last input
    assert t.windows["0xc"].last_used == T0 - 50 * H  # median of its neighbours
    assert t.windows["0xf"].last_used == T0  # focused
    assert not t.estimate(samples, {}, {})


def test_pixel_targets_only_visible_uncovered_non_terminals():
    cs = [client("0xt"), client("0xm", cls="mpv"), client("0xh", cls="mpv", ws=9),
          client("0xu", cls="mpv", ws=5), client("0xf", cls="mpv", ws=5, fullscreen=2)]
    assert us.pixel_targets(cs, {4, 5}) == {"0xm": "10,10 380x280", "0xf": "10,10 380x280"}


def test_window_ptys_finds_the_child_terminal():
    master, slave = pty.openpty()
    p = subprocess.Popen(["setsid", "--ctty", "sleep", "30"], stdin=slave)
    try:
        for _ in range(100):
            if os.ttyname(slave) in us.window_ptys(os.getpid(), children_map()):
                break
            import time

            time.sleep(0.02)
        else:
            pytest.fail("pty not found")
    finally:
        p.kill()
        p.wait()
        os.close(master)
        os.close(slave)


def test_actual_tags_sees_stale_tags_when_asked():
    cs = [client("0xa", tags=["stale-3*", "other"])]
    assert actual_tags(cs) == {"0xa": set()}
    assert actual_tags(cs, frozenset(us.STALE_TAGS)) == {"0xa": {"stale-3"}}
