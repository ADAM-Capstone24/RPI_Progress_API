"""A pretend Duet board for testing the HMI without hardware.

It serves the same rr_connect / rr_model / rr_disconnect requests as RepRapFirmware 3
and "runs" a real G-code file: the tools move along the G0/G1 moves at the programmed
feed rates (optionally sped up), and the object model reports where they are.

Like the real board, job.filePosition runs AHEAD of the tools (moves are read into a
queue before they execute), so the HMI's progress tracker can be tested honestly.

    python fake_duet.py ../Software_ADAM/test_parts/AMPL_Test_Sheet1_DSIF/AMPL_Test_Sheet1.nc --speed 20
    python duet.py 127.0.0.1:8081            # in another window

Only what the HMI uses is simulated: no heaters, no pause, no uploads.
"""

import argparse
import bisect
import json
import math
import random
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

AXES = ("X", "Y", "Z", "U", "V", "W")

FAKE_DWC_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Fake Duet</title>
<style>body{margin:0;height:100vh;display:flex;align-items:center;justify-content:center;
background:#1e1e1e;color:#ddd;font:18px system-ui,sans-serif;text-align:center}
b{color:#fff;font-size:24px}</style></head><body><div><b>Fake Duet</b><br><br>
On the real machine, Duet Web Control appears here<br>(machine status, jog, pause, cancel, files).</div>
</body></html>"""
TOP, BOT = AXES[:3], AXES[3:]


@dataclass
class Move:
    start: float         # s from the job start
    duration: float      # s
    p0: tuple            # positions of all AXES before the move
    p1: tuple            # ... and after
    line_end: int        # byte just after this move's line


def plan_moves(data: bytes, rapid_feed=3000.0):
    """Turn G-code into timed moves. A move's time is its longer tool travel / feed."""
    moves, pos, feed, mode, t, offset = [], [0.0] * 6, 1000.0, 0, 0.0, 0
    for raw in data.split(b"\n"):
        offset += len(raw) + 1
        line = raw.decode("utf-8", "replace").split(";")[0]
        while "(" in line:  # drop ( ... ) comments
            a = line.index("(")
            b = line.find(")", a)
            line = line[:a] + (line[b + 1:] if b >= 0 else "")
        words = {}
        for w in line.upper().split():
            if len(w) > 1 and w[0].isalpha():
                try:
                    words.setdefault(w[0], float(w[1:]))
                except ValueError:
                    pass
        if "G" in words and words["G"] in (0, 1):
            mode = int(words["G"])
        if "F" in words:
            feed = words["F"]
        new = [words.get(a, pos[i]) for i, a in enumerate(AXES)]
        if new == pos:
            continue
        dist = max(math.dist(pos[:3], new[:3]), math.dist(pos[3:], new[3:]))
        dur = dist / (rapid_feed if mode == 0 else feed) * 60.0
        moves.append(Move(t, dur, tuple(pos), tuple(new), min(offset, len(data))))
        t += dur
        pos = new
    return moves


class FakeDuet:
    def __init__(self, gcode=None, name="0:/gcodes/part.nc", password="", speed=1.0,
                 lookahead=8, wait=0.0):
        self.password = password
        self.speed = speed
        self.lookahead = lookahead    # moves read ahead of the one executing
        self.sessions = set()
        self.frozen_time = None       # tests: set to a number of seconds to stop the clock
        self.requests = 0
        self.positions = (0.0,) * 6
        self.last_file = None
        self._job = None
        self._server = None
        if gcode is not None:
            self.start_job(gcode, name, wait)

    # ---- the simulated job ------------------------------------------------------
    def start_job(self, gcode, name="0:/gcodes/part.nc", wait=0.0, start_at=0.0):
        """wait: real seconds idle before starting. start_at: 0..1, skip that much of the job."""
        data = Path(gcode).read_bytes() if isinstance(gcode, (str, Path)) else bytes(gcode)
        moves = plan_moves(data)
        total = moves[-1].start + moves[-1].duration if moves else 0.0
        self._job = {"name": name, "size": len(data), "moves": moves,
                     "starts": [m.start for m in moves], "total": total,
                     "t0": time.monotonic() + wait - start_at * total / max(self.speed, 1e-9)}

    def job_time(self):
        """Simulated seconds since the job started (negative while waiting to start)."""
        if self.frozen_time is not None:
            return self.frozen_time
        return (time.monotonic() - self._job["t0"]) * self.speed

    def snapshot(self):
        """(status, positions, job fields) at the current simulated time."""
        j = self._job
        if j is None:
            return "idle", self.positions, None
        t = self.job_time()
        if t < 0:
            return "idle", self.positions, None
        if t >= j["total"]:  # finished
            if j["moves"]:
                self.positions = j["moves"][-1].p1
            self.last_file, self._job = j["name"], None
            return "idle", self.positions, None
        k = max(0, bisect.bisect_right(j["starts"], t) - 1)
        m = j["moves"][k]
        f = 0.0 if m.duration <= 0 else min(1.0, (t - m.start) / m.duration)
        pos = tuple(a + (b - a) * f for a, b in zip(m.p0, m.p1))
        read_to = j["moves"][min(k + self.lookahead, len(j["moves"]) - 1)].line_end
        left = j["total"] - t
        return "processing", pos, {"filePosition": read_to, "duration": t, "timesLeft": {"file": left}}

    def model(self, key="", flags=""):
        status, pos, job = self.snapshot()
        live = "f" in flags
        axes = []
        for letter, v in zip(AXES, pos):
            a = {"userPosition": round(v, 4), "machinePosition": round(v, 4)}
            if not live:  # like RRF, letters are not "frequently changing" values
                a = {"letter": letter, "homed": True, **a}
            axes.append(a)
        job_branch = {"filePosition": None, "duration": None, "timesLeft": {"file": None}}
        if job:
            job_branch.update(job)
        if not live:
            name = self._job["name"] if job else None
            size = self._job["size"] if job else None
            job_branch["file"] = {"fileName": name, "size": size}
            job_branch["lastFileName"] = self.last_file
        root = {"state": {"status": status, "upTime": int(time.monotonic())},
                "move": {"axes": axes}, "job": job_branch}
        node = root
        for part in [p for p in key.split(".") if p]:
            node = node.get(part) if isinstance(node, dict) else None
        return node

    # ---- HTTP -------------------------------------------------------------------
    def serve(self, host="127.0.0.1", port=0):
        """Start answering requests in a background thread. Returns the base URL."""
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, obj, code=200):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                fake.requests += 1
                url = urllib.parse.urlparse(self.path)
                q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query, keep_blank_values=True).items()}
                if url.path in ("/", "/index.html"):   # stands in for Duet Web Control
                    body = FAKE_DWC_PAGE.encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    return self.wfile.write(body)
                if url.path == "/rr_connect":
                    if q.get("password", "") != fake.password:
                        return self.reply({"err": 1})
                    key = random.randint(1, 2**31)
                    fake.sessions.add(key)
                    return self.reply({"err": 0, "sessionTimeout": 8000, "boardType": "fake",
                                       "apiLevel": 1, "sessionKey": key})
                key = self.headers.get("X-Session-Key")
                if not key or not key.isdigit() or int(key) not in fake.sessions:
                    return self.reply({"err": "not connected"}, 401)
                if url.path == "/rr_disconnect":
                    fake.sessions.discard(int(key))
                    return self.reply({"err": 0})
                if url.path == "/rr_model":
                    k, flags = q.get("key", ""), q.get("flags", "")
                    return self.reply({"key": k, "flags": flags, "result": fake.model(k, flags)})
                self.reply({"err": "unknown request"}, 404)

        self._server = ThreadingHTTPServer((host, port), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        h, p = self._server.server_address[:2]
        return f"http://{h}:{p}"

    def stop(self):
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Pretend Duet board that runs a G-code file.")
    ap.add_argument("gcode", nargs="?", help=".nc file to 'run' (omit for an idle board)")
    ap.add_argument("--port", type=int, default=8081)
    ap.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to allow other computers")
    ap.add_argument("--speed", type=float, default=1.0, help="run this many times faster than real")
    ap.add_argument("--wait", type=float, default=0.0, help="seconds idle before the job starts")
    ap.add_argument("--start-at", type=float, default=0.0, metavar="PERCENT",
                    help="start this far into the job, e.g. 60 (for looking at the screen)")
    ap.add_argument("--password", default="")
    a = ap.parse_args(argv)

    fake = FakeDuet(password=a.password, speed=a.speed)
    if a.gcode:
        name = "0:/gcodes/" + Path(a.gcode).name
        fake.start_job(a.gcode, name, a.wait, start_at=min(max(a.start_at, 0.0), 100.0) / 100)
        total = fake._job["total"]
        print(f"Running {Path(a.gcode).name}: {len(fake._job['moves'])} moves, "
              f"{total / 60:.1f} min of machine time, {total / 60 / a.speed:.1f} min at --speed {a.speed}",
              flush=True)
    url = fake.serve(a.host, a.port)
    print(f"Fake Duet at {url}  (Ctrl+C to stop)", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        fake.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
