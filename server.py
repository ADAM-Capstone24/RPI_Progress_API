"""The HMI web server: polls the Duet, tracks progress, serves the page, logs positions.

    python server.py                       # settings from hmi.toml
    python server.py --duet 127.0.0.1:8081 --jobs ..\\Software_ADAM\\test_parts\\AMPL_Test_Sheet1_DSIF

Then open http://localhost:8080 (on the Pi's screen) or http://<pi address>:8080.

    Duet --(poll 4x/s)--> DuetPoller --> Tracker --> Progress --+--> every open page (live stream)
                                                                +--> logs/<part>_<time>.csv

Addresses:
    /                 the page (files in web/)
    /api/status       latest progress, JSON
    /api/events       live stream of progress (Server-Sent Events: the browser keeps the
                      connection open and the server writes "data: {...}" for each update;
                      the browser reconnects by itself if the connection drops)
    /api/job          planned path of the current job (XY of both tools), for drawing
    /api/config       what the tabs show: Duet Web Control, camera and website addresses
    /api/embed-check  ?target=duet or ?site=N: can that page be shown inside the HMI?
                      (only for addresses in hmi.toml, never arbitrary ones)
    /api/command      machine commands: switched off, see "Command hook" below

Standard library only.
"""

import argparse
import csv
import json
import mimetypes
import queue
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from config import DEFAULT_CONFIG, ConfigError, HmiConfig, load_config
from duet import DuetClient, DuetPoller, DuetStatus
from progress import APPROACH, FORMING, RETRACT, JobLibrary, Progress, Tracker

WEB_DIR = Path(__file__).with_name("web")
KEEPALIVE = 15.0   # s between keep-alive comments on an idle event stream

# ---- Command hook -------------------------------------------------------------------
# Machine commands from the screen. Today every command is refused. To add
# pause/resume later ("option 1": the tools stay clamped on the sheet, with empty
# pause.g / resume.g on the Duet), all three of these are needed:
#   1. add DuetClient.send_code(code) to duet.py   (GET /rr_gcode?gcode=M25)
#   2. fill in COMMANDS:  {"pause": "M25", "resume": "M24"}
#   3. add the buttons to the page and set [controls] enabled = true in hmi.toml
# The screen is never the emergency stop: keep the hardwired E-stop.
COMMANDS: dict = {}


class _NoDuet:
    """Stands in for the Duet until an address is set in hmi.toml."""

    def status(self):
        return DuetStatus(online=False, error="no Duet address set ([duet] host in hmi.toml)",
                          received=time.time())

    def disconnect(self):
        pass


class JobLog:
    """One CSV per job with the live tool positions: planned vs actual, for analysis."""

    COLUMNS = ["time", "elapsed_s", "phase", "point", "segment_fraction", "contour",
               "X", "Y", "Z", "U", "V", "W",
               "plan_top_x", "plan_top_y", "plan_top_z", "plan_bot_x", "plan_bot_y", "plan_bot_z",
               "deviation_mm", "file_position"]

    def __init__(self, folder):
        self.folder = Path(folder)
        self.path = None
        self._file = self._writer = None
        self._job_id = None
        self._rows = 0

    def record(self, st: DuetStatus, p: Progress):
        if not st.online:
            return                              # keep the file open; the job may continue
        if p.phase not in (APPROACH, FORMING, RETRACT):
            self.close()                        # job over (or none)
            return
        if p.job_id != self._job_id:
            self.close()
            self._open(p)
        live = (p.live_top or [None] * 3) + (p.live_bottom or [None] * 3)
        plan = (p.planned_top or [None] * 3) + (p.planned_bottom or [None] * 3)
        self._writer.writerow(
            [time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.received)) + f".{int(st.received * 1000) % 1000:03d}",
             _num(st.duration, 2), p.phase, "" if p.point is None else p.point,
             _num(p.segment_fraction, 3), "" if p.contour is None else p.contour,
             *[_num(v, 4) for v in live], *[_num(v, 3) for v in plan],
             _num(p.deviation, 4), "" if st.file_position is None else st.file_position])
        self._rows += 1
        if self._rows % 20 == 0:
            self._file.flush()

    def _open(self, p: Progress):
        self.folder.mkdir(parents=True, exist_ok=True)
        stem = Path(p.job_name or "job").stem
        self.path = self.folder / f"{stem}_{time.strftime('%Y%m%d-%H%M%S')}.csv"
        self._file = open(self.path, "w", newline="", encoding="utf-8")
        self._writer = csv.writer(self._file)
        self._writer.writerow(self.COLUMNS)
        self._job_id, self._rows = p.job_id, 0

    def close(self):
        if self._file:
            self._file.close()
        self._file = self._writer = None
        self._job_id = None


def _num(v, decimals):
    return "" if v is None else f"{v:.{decimals}f}"


def check_embeddable(url: str, timeout: float = 4.0) -> dict:
    """Can `url` be shown inside the HMI page (in an iframe)?

    Websites say "don't show me inside other sites" with the X-Frame-Options header, or
    with frame-ancestors in Content-Security-Policy. Browsers then show a blank or an
    error box. Checking first lets the tab explain instead.
    Returns {"embeddable": True / False / None (couldn't reach it), "reason": "..."}.
    """
    req = urllib.request.Request(url, headers={"User-Agent": "DSIF-HMI embed check"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:   # only the headers are needed
            headers = r.headers
    except urllib.error.HTTPError as e:
        headers = e.headers
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"embeddable": None, "reason": f"can't reach it ({getattr(e, 'reason', e)})"}
    xfo = (headers.get("X-Frame-Options") or "").strip().lower()
    if xfo in ("deny", "sameorigin"):
        return {"embeddable": False, "reason": f"the site forbids being shown inside other pages "
                                               f"(X-Frame-Options: {xfo.upper()})"}
    for directive in (headers.get("Content-Security-Policy") or "").split(";"):
        words = directive.split()
        if words and words[0].lower() == "frame-ancestors" and "*" not in words[1:]:
            return {"embeddable": False, "reason": "the site only allows being shown inside its own pages "
                                                   "(Content-Security-Policy frame-ancestors)"}
    return {"embeddable": True, "reason": ""}


class HmiService:
    """Everything except HTTP: polling, tracking, logging, and the list of open pages."""

    def __init__(self, cfg: HmiConfig, client=None):
        self.cfg = cfg
        if client is None:
            client = DuetClient(cfg.duet.host, cfg.duet.password, cfg.duet.timeout) \
                if cfg.duet.host else _NoDuet()
        self.client = client
        self.tracker = Tracker(JobLibrary(cfg.jobs.folder), window=cfg.jobs.window,
                               off_path_mm=cfg.jobs.off_path_mm)
        self.log = JobLog(cfg.log.folder) if cfg.log.enabled else None
        self.progress = Progress(phase="starting", message="Starting up")
        self.poller = DuetPoller(client, cfg.duet.poll_interval, on_status=self._on_status)
        self._subs = set()
        self._lock = threading.Lock()
        self._job_cache = (None, None)   # (job_id, JSON bytes)
        self._embed_cache = {}           # url -> (time, embed-check result)
        self._http = None

    # ---- each new status from the Duet -------------------------------------------
    def _on_status(self, st: DuetStatus):
        p = self.tracker.update(st)
        self.progress = p
        if self.log:
            try:
                self.log.record(st, p)
            except OSError as e:   # e.g. disk full: keep the display running
                print(f"log write failed: {e}", file=sys.stderr)
        self._broadcast(self.message())

    def message(self) -> str:
        d = self.progress.to_dict()
        d["server_time"] = time.time()
        d["controls"] = self.cfg.controls.enabled
        return json.dumps(d)

    # ---- open pages (event streams) -------------------------------------------------
    def subscribe(self) -> queue.Queue:
        q = queue.Queue(maxsize=8)
        with self._lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            self._subs.discard(q)

    def _broadcast(self, msg):
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(msg)
            except queue.Full:  # a slow page: drop its oldest update, keep the newest
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                q.put_nowait(msg)

    @property
    def page_count(self) -> int:
        with self._lock:
            return len(self._subs)

    # ---- data for drawing the path ---------------------------------------------------
    def job_json(self):
        """The current job's planned path (XY), or None. Built once per job."""
        job = self.tracker.current_job
        if job is None:
            return None
        jid = Tracker.job_id(job)
        if self._job_cache[0] != jid:
            def xy(pts):
                return None if pts is None else [[round(p[0], 2), round(p[1], 2)] for p in pts]
            all_xy = [p[:2] for p in (job.top or []) + (job.bottom or [])]
            xs, ys = [p[0] for p in all_xy], [p[1] for p in all_xy]
            data = {"job_id": jid, "gcode_file": job.gcode_file, "points": job.n,
                    "contour_ends": job.contour_ends, "z_levels": job.z_levels,
                    "top": xy(job.top), "bottom": xy(job.bottom),
                    "bounds": [min(xs), min(ys), max(xs), max(ys)]}
            self._job_cache = (jid, json.dumps(data, separators=(",", ":")).encode())
        return self._job_cache[1]

    # ---- the tabs ------------------------------------------------------------------------
    def page_config(self) -> dict:
        """What the page needs for its tabs. No passwords."""
        c = self.cfg
        return {"duet_url": c.duet_page, "return_after_s": c.tabs.return_after_s,
                "camera": {"url": c.camera.url, "type": c.camera.type},
                "sites": [{"name": s.name, "url": s.url} for s in c.sites],
                "controls": c.controls.enabled}

    def embed_check(self, target: str = None, site: str = None):
        """(HTTP status, reply) for /api/embed-check. Only addresses from hmi.toml are checked."""
        if target == "duet":
            url = self.cfg.duet_page
        elif site is not None and site.isdigit() and int(site) < len(self.cfg.sites):
            url = self.cfg.sites[int(site)].url
        else:
            return 404, {"error": "unknown target"}
        if not url:
            return 404, {"error": "no address set"}
        now = time.monotonic()
        hit = self._embed_cache.get(url)
        if hit and now - hit[0] < (600 if hit[1]["embeddable"] is not None else 10):
            return 200, hit[1]
        result = check_embeddable(url)
        self._embed_cache[url] = (now, result)
        return 200, result

    # ---- command hook (see the top of this file) ----------------------------------------
    def command(self, name: str):
        """Returns (HTTP status, reply)."""
        if not self.cfg.controls.enabled:
            return 403, {"ok": False, "error": "Machine controls are switched off "
                                               "([controls] enabled = false in hmi.toml)"}
        if not COMMANDS:
            return 501, {"ok": False, "error": "Machine commands are not implemented yet"}
        if name not in COMMANDS:
            return 400, {"ok": False, "error": f"unknown command '{name}'"}
        send = getattr(self.client, "send_code", None)
        if send is None:
            return 501, {"ok": False, "error": "the Duet client cannot send commands"}
        send(COMMANDS[name])
        return 200, {"ok": True, "sent": COMMANDS[name]}

    # ---- start / stop ------------------------------------------------------------------------
    def start(self, host=None, port=None) -> str:
        """Start polling and serving. Returns the base URL."""
        host = self.cfg.server.host if host is None else host
        port = self.cfg.server.port if port is None else port
        self._http = ThreadingHTTPServer((host, port), _make_handler(self))
        self._http.daemon_threads = True
        threading.Thread(target=self._http.serve_forever, name="http", daemon=True).start()
        self.poller.start()
        h, p = self._http.server_address[:2]
        return f"http://{'127.0.0.1' if h == '0.0.0.0' else h}:{p}"

    def stop(self):
        self.poller.stop()
        with self._lock:
            subs = list(self._subs)
        for q in subs:          # tell open event streams to finish
            try:
                q.put_nowait(None)
            except queue.Full:
                pass
        if self._http:
            self._http.shutdown()
            self._http.server_close()
        if self.log:
            self.log.close()


def _make_handler(svc: HmiService):
    class Handler(BaseHTTPRequestHandler):
        server_version = "DSIF-HMI"

        def log_message(self, *args):
            pass

        def send_bytes(self, body: bytes, ctype="application/json", code=200):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)

        def send_json(self, obj, code=200):
            self.send_bytes(json.dumps(obj).encode(), code=code)

        def do_GET(self):
            url = urllib.parse.urlparse(self.path)
            path = url.path
            if path == "/api/config":
                return self.send_json(svc.page_config())
            if path == "/api/embed-check":
                q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
                code, reply = svc.embed_check(q.get("target"), q.get("site"))
                return self.send_json(reply, code)
            if path == "/api/status":
                return self.send_bytes(svc.message().encode())
            if path == "/api/events":
                return self.events()
            if path == "/api/job":
                body = svc.job_json()
                return self.send_bytes(body) if body else self.send_json({"error": "no job"}, 404)
            return self.static(path)

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            if path != "/api/command":
                return self.send_json({"error": "not found"}, 404)
            try:
                n = min(int(self.headers.get("Content-Length", 0)), 10_000)
                name = str(json.loads(self.rfile.read(n) or b"{}").get("command", ""))
            except (ValueError, AttributeError):
                return self.send_json({"ok": False, "error": "send JSON like {\"command\": \"...\"}"}, 400)
            code, reply = svc.command(name)
            self.send_json(reply, code)

        def static(self, path):
            rel = urllib.parse.unquote(path).lstrip("/") or "index.html"
            target = (WEB_DIR / rel).resolve()
            if WEB_DIR.resolve() not in target.parents or not target.is_file():
                return self.send_json({"error": "not found"}, 404)   # also stops "../" tricks
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith(("javascript", "json")):
                ctype += "; charset=utf-8"
            self.send_bytes(target.read_bytes(), ctype)

        def events(self):
            q = svc.subscribe()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                # retry: how long the browser waits before reconnecting if we go away.
                self.write_event("retry: 2000\n\n")
                self.write_event(f"data: {svc.message()}\n\n")   # current state straight away
                while True:
                    try:
                        msg = q.get(timeout=KEEPALIVE)
                    except queue.Empty:
                        self.write_event(": keep-alive\n\n")    # a comment line; the page ignores it
                        continue
                    if msg is None:                              # server stopping
                        break
                    self.write_event(f"data: {msg}\n\n")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass                                             # the page was closed
            finally:
                svc.unsubscribe(q)

        def write_event(self, text):
            self.wfile.write(text.encode())
            self.wfile.flush()

    return Handler


def _lan_address():
    """This computer's address on the local network (for the start-up message)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))   # no packet is sent; just picks the interface
            return s.getsockname()[0]
    except OSError:
        return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="DSIF live-progress HMI server.")
    ap.add_argument("--config", help="settings file (default: hmi.toml next to this script)")
    ap.add_argument("--duet", help="Duet address (overrides hmi.toml), e.g. 127.0.0.1:8081 for fake_duet.py")
    ap.add_argument("--jobs", help="folder of job files (overrides hmi.toml)")
    ap.add_argument("--port", type=int, help="web port (overrides hmi.toml)")
    ap.add_argument("--no-log", action="store_true", help="don't write position logs")
    a = ap.parse_args(argv)

    try:
        cfg = load_config(a.config or DEFAULT_CONFIG)
    except ConfigError as e:
        print(f"ERROR: {e}")
        return 2
    if a.duet:
        cfg.duet.host = a.duet
    if a.jobs:
        cfg.jobs.folder = Path(a.jobs).expanduser().resolve()
    if a.port is not None:
        cfg.server.port = a.port
    if a.no_log:
        cfg.log.enabled = False

    svc = HmiService(cfg)
    try:
        url = svc.start()
    except OSError as e:
        print(f"ERROR: cannot listen on port {cfg.server.port}: {e} (is the server already running?)")
        return 1
    print(f"HMI running at {url}", flush=True)
    if cfg.server.host == "0.0.0.0" and _lan_address():
        print(f"  from other computers: http://{_lan_address()}:{svc._http.server_address[1]}")
    print(f"  Duet: {cfg.duet.host or '(no address set)'}   job files: {cfg.jobs.folder}")
    print(f"  logs: {cfg.log.folder if cfg.log.enabled else 'off'}   "
          f"controls: {'ON' if cfg.controls.enabled else 'off'}")
    print("Ctrl+C to stop", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        svc.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
