import json
import socket
import threading
import time

import pytest

from hyprmeta import cli
from hyprmeta.cli import HyprmetaError


@pytest.fixture
def hyprland(tmp_path, monkeypatch):
    """A fake Hyprland request socket at $XDG_RUNTIME_DIR/hypr/<sig>/.socket.sock that
    answers like a loaded compositor: the reply in uneven pieces with pauses, then EOF."""
    inst = tmp_path / "hypr" / "sig"
    inst.mkdir(parents=True)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "sig")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(inst / ".socket.sock"))
    srv.listen(4)
    state = {"reply": b"", "requests": [], "silent": False}

    def serve():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                state["requests"].append(conn.recv(4096).decode())
                if state["silent"]:
                    time.sleep(1.0)
                    continue
                data, i = state["reply"], 0
                for size in [8192, 8192, 8192, 8192, 4096, 3000]:  # a short piece mid-reply
                    conn.sendall(data[i:i + size])
                    i += size
                    time.sleep(0.01)
                conn.sendall(data[i:])

    threading.Thread(target=serve, daemon=True).start()
    yield state
    srv.close()


def test_a_big_reply_arrives_whole_despite_short_reads(hyprland):
    clients = [{"address": f"0x{i:x}", "title": f"⠋ window {i} | ✳ ünïcode"} for i in range(1200)]
    hyprland["reply"] = json.dumps(clients).encode()
    assert len(hyprland["reply"]) > 73_000  # hyprctl cut such replies at ~36 or ~73 KB
    assert cli.Hypr().clients() == clients
    assert hyprland["requests"] == ["j/clients"]


def test_a_silent_compositor_is_a_clear_error(hyprland):
    hyprland["silent"] = True
    with pytest.raises(HyprmetaError, match=r"request 'j/monitors': timed out"):
        cli.hypr_request("j/monitors", timeout=0.2)


def test_instance_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    with pytest.raises(HyprmetaError, match="XDG_RUNTIME_DIR is not set"):
        cli.hypr_instance_dir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.delenv("HYPRLAND_INSTANCE_SIGNATURE", raising=False)
    with pytest.raises(HyprmetaError, match="unreadable"):
        cli.hypr_instance_dir()
    (tmp_path / "hypr" / "old").mkdir(parents=True)
    time.sleep(0.01)
    (tmp_path / "hypr" / "new").mkdir()
    assert cli.hypr_instance_dir() == str(tmp_path / "hypr" / "new")


def test_only_json_queries_bypass_hyprctl(monkeypatch):
    asked = []
    monkeypatch.setattr(cli, "hypr_request", lambda req: asked.append(req) or "[]")

    class Proc:
        returncode, stdout, stderr = 0, "ok", ""

    ran = []
    monkeypatch.setattr(cli.subprocess, "run", lambda argv, **kw: ran.append(argv) or Proc())
    assert cli._run_hyprctl(["-j", "clients"]) == "[]"
    assert cli._run_hyprctl(["-j", "instances"]) == "ok"  # hyprctl's own, the socket does not know it
    assert cli._run_hyprctl(["dispatch", "workspace", "5"]) == "ok"
    assert cli._run_hyprctl(["--batch", "dispatch workspace 5"]) == "ok"
    assert asked == ["j/clients"]
    assert ran == [["hyprctl", "-j", "instances"], ["hyprctl", "dispatch", "workspace", "5"],
                   ["hyprctl", "--batch", "dispatch workspace 5"]]
