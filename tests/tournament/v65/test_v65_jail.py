"""The jail: no network except the model's address, and nothing of the organizer's in sight."""

from __future__ import annotations

import http.server
import json
import subprocess
import sys
import threading

import pytest

from crypto_trade.tournament.v65 import design as d

sys.path.insert(0, str(d.ROOT / "tools"))
import v65_gate  # noqa: E402
import v65_jail  # noqa: E402

pytestmark = pytest.mark.skipif(
    not (v65_jail.STAGE / "venv").exists(), reason="needs the teams' Python"
)
PROBE = """
import json, os, socket, subprocess, sys
import numpy, pandas, lightgbm, t62sdk
port = int(sys.argv[1])
def reached(work):
    try:
        return work()
    except Exception as error:
        return type(error).__name__ + ": " + str(error)
def direct(host, port):
    socket.create_connection((host, port), 3).close()
    return "connected"
def through_proxy(address):
    s = socket.create_connection(("127.0.0.1", 3128), 5)
    s.sendall(f"CONNECT {address} HTTP/1.1\\r\\n\\r\\n".encode())
    reply = s.recv(100).split(b"\\r\\n")[0].decode()
    if " 200 " in reply:
        s.sendall(b"GET / HTTP/1.0\\r\\n\\r\\n")
        reply += "|" + b"".join(iter(lambda: s.recv(4096), b"")).split(b"\\r\\n\\r\\n")[1].decode()
    return reply
def write(path):
    open(path, "w").write("x")
    return "written"
print(json.dumps({
    "organizer": reached(lambda: direct("127.0.0.1", port)),
    "internet": reached(lambda: direct("1.1.1.1", 443)),
    "model": reached(lambda: through_proxy(f"127.0.0.1:{port}")),
    "prices": reached(lambda: through_proxy("data.binance.vision:443")),
    "lane": reached(lambda: write("/work/lane/x")),
    "kit": reached(lambda: write("/work/kit/x")),
    "home": sorted(os.listdir(os.environ["HOME"])),
    "work": sorted(os.listdir("/work")),
    "terminal": subprocess.run(["env", "-i", "HOME=" + os.environ["HOME"], "/work/kit/py", "-c",
        "import numpy, pandas, scipy, sklearn, statsmodels, lightgbm, t62sdk, t14data, os;"
        "print(os.environ['T14_TRAINING_DATA'], os.environ['OMP_NUM_THREADS'])"],
        capture_output=True, text=True).stdout,
    "secrets": [k for k in os.environ if "KEY" in k or "BINANCE" in k],
}))
"""


class _Model(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"answer")

    def log_message(self, *args):
        pass


def test_only_the_model_is_reachable_and_only_the_lane_is_writable(tmp_path, monkeypatch):
    monkeypatch.setenv("BINANCE_API_KEY", "not-for-teams")
    for name in ("stage/lane", "data", "home"):
        (tmp_path / name).mkdir(parents=True)
    stage = tmp_path / "stage"
    (stage / "prompt.md").write_text("hello")
    (stage / "lane/probe.py").write_text(PROBE)
    model = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    door = v65_gate.Gate(stage / "gate.sock", f"127.0.0.1:{model.server_port}")
    argv = v65_jail.jail(
        stage,
        kit=d.ROOT / "tournament/top40-v65/kit",
        data=tmp_path / "data",
        home=tmp_path / "home",
        command=["python", "/work/lane/probe.py", str(model.server_port)],
    )
    done = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    seen = json.loads(done.stdout)
    assert "connected" not in (seen["organizer"], seen["internet"]), seen
    assert seen["model"].endswith("|answer"), seen
    assert " 403 " in seen["prices"] and door.refused == ["CONNECT data.binance.vision:443"]
    assert seen["lane"] == "written" and "Read-only" in seen["kit"]
    # .config is made by a library inside the team's own empty home
    assert set(seen["home"]) <= {".hermes", ".config", v65_jail.STAGE.name}, seen["home"]
    assert set(seen["work"]) == {"data", "gate.py", "gate.sock", "kit", "lane", "prompt.md"}
    # the agent's terminal drops our settings, so the kit's own launcher must bring them back
    assert seen["terminal"].split() == ["/work/data/training", "1"], seen["terminal"]
    assert seen["secrets"] == []
