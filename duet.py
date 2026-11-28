"""Read live status from a Duet board over the network (RepRapFirmware 3, standalone).

This is READ-ONLY on purpose: it asks the board what it is doing and never sends
G-code. (Pause/resume will be added later as a separate, switched-off-by-default part.)

How the Duet reports its status
-------------------------------
RepRapFirmware keeps everything it knows in one big tree called the "object model"
(the same data Duet Web Control shows). Over HTTP:

    GET /rr_connect?password=...      start a session (RRF 3.5+ returns a sessionKey,
                                      which must be sent back in an X-Session-Key header)
    GET /rr_model?key=&flags=d99fn    the parts of the tree that change all the time
    GET /rr_model?key=job&flags=d99vn one branch ("job"), every field
    GET /rr_disconnect                end the session

Each reply looks like {"key": "...", "flags": "...", "result": {...the branch...}}.
The fields this HMI uses:

    state.status             "idle", "processing" (running a job), "paused", "halted", ...
    move.axes[i].letter      "X", "Y", "Z", "U", "V", "W"
    move.axes[i].userPosition  where the axis is now, in G-code coordinates (mm)
    job.file.fileName        the running file, e.g. "0:/gcodes/part.nc" (null when idle)
    job.file.size            its size in bytes
    job.filePosition         how many bytes of it have been read (runs a little AHEAD
                             of the tools, because moves are queued before they run)
    job.duration             seconds since the job started
    job.timesLeft.file       the board's own estimate of seconds left (may be null)

Flags: d99 = whole depth, f = only frequently-changing values (cheap to ask for often),
v = verbose (every field), n = include fields that are null.

Try it:
    python duet.py 192.168.1.50      # or with no address, to use hmi.toml
    python fake_duet.py part.nc      # in another window, then: python duet.py 127.0.0.1:8081
"""

import argparse
import json
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Optional

FAST_FLAGS = "d99fn"   # live values: asked for on every poll
SLOW_FLAGS = "d99vn"   # every field: asked for every SLOW_EVERY seconds
SLOW_EVERY = 2.0
JOB_STATES = ("processing", "pausing", "paused", "resuming", "cancelling", "simulating")


class DuetError(Exception):
    pass


class SessionLost(DuetError):
    """The board no longer knows our session (e.g. it rebooted). Reconnecting fixes it."""


@dataclass
class DuetStatus:
    """One snapshot of the board. online=False means the last request failed."""
    online: bool = False
    state: str = "offline"
    positions: dict = field(default_factory=dict)   # axis letter -> mm, e.g. {"X": 1.3, ...}
    file_name: Optional[str] = None                 # running job, or None
    file_size: Optional[int] = None
    file_position: Optional[int] = None             # bytes read so far
    duration: Optional[float] = None                # s since the job started
    time_left: Optional[float] = None               # board's estimate, s
    received: float = 0.0                           # time.time() when this was read
    error: Optional[str] = None

    @property
    def job_running(self) -> bool:
        return self.online and self.state in JOB_STATES

    @property
    def fraction_read(self) -> Optional[float]:
        if self.file_position is None or not self.file_size:
            return None
        return min(1.0, self.file_position / self.file_size)


class DuetClient:
    """Talks to one board. status() never raises: on failure it returns online=False."""

    def __init__(self, host: str, password: str = "", timeout: float = 2.0):
        if not host.strip():
            raise DuetError("no Duet address set (edit [duet] host in hmi.toml)")
        h = host.strip().rstrip("/")
        self.base_url = h if "://" in h else f"http://{h}"
        self.password = password
        self.timeout = timeout
        self._session_key = None
        self._connected = False
        self._letters = []          # axis letters, by index (from the slow request)
        self._job = {}              # last "job" branch (from the slow request)
        self._last_slow = 0.0
        self._last_state = None

    # ---- low level -------------------------------------------------------------
    def _get(self, path: str, params: dict = None) -> dict:
        url = self.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote, safe="")
        headers = {}
        if self._session_key is not None:
            headers["X-Session-Key"] = str(self._session_key)
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                body = r.read()
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise SessionLost(f"board refused the request (HTTP {e.code})") from None
            raise DuetError(f"HTTP {e.code} {e.reason} from {path}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise DuetError(f"cannot reach {self.base_url} ({getattr(e, 'reason', e)})") from None
        try:
            return json.loads(body) if body else {}
        except ValueError:
            raise DuetError(f"{path} did not return JSON") from None

    def connect(self):
        r = self._get("/rr_connect", {"password": self.password,
                                      "time": time.strftime("%Y-%m-%dT%H:%M:%S")})
        err = r.get("err", 0)
        if err == 1:
            raise DuetError("wrong board password (check [duet] password in hmi.toml)")
        if err == 2:
            raise DuetError("board has no free sessions (close Duet Web Control tabs on it)")
        if err:
            raise DuetError(f"rr_connect error {err}")
        self._session_key = r.get("sessionKey")   # None on RRF before 3.5
        self._connected = True
        self._last_slow = 0.0                     # re-read the slow fields

    def disconnect(self):
        if self._connected:
            try:
                self._get("/rr_disconnect")
            except DuetError:
                pass
        self._connected = False
        self._session_key = None

    def read_model(self, key: str = "", flags: str = FAST_FLAGS):
        """One rr_model request; returns its "result". Reconnects once if the session was lost."""
        if not self._connected:
            self.connect()
        try:
            r = self._get("/rr_model", {"key": key, "flags": flags})
        except SessionLost:
            self.connect()
            r = self._get("/rr_model", {"key": key, "flags": flags})
        if "result" not in r:
            raise DuetError(f"rr_model returned no result (reply: {str(r)[:80]})")
        return r["result"]

    # ---- the useful part --------------------------------------------------------
    def status(self) -> DuetStatus:
        try:
            fast = self.read_model("", FAST_FLAGS) or {}
            state = (fast.get("state") or {}).get("status", "unknown")
            fast_job = fast.get("job") or {}
            # Re-read the slow fields now and then, and straight away when anything
            # suggests a different job (state change, file position going backwards).
            pos = fast_job.get("filePosition")
            old_pos = (self._job or {}).get("filePosition")
            if (time.monotonic() - self._last_slow > SLOW_EVERY or state != self._last_state
                    or (pos is not None and old_pos is not None and pos < old_pos)):
                self._read_slow()
            self._last_state = state
            return self._build(fast, state)
        except DuetError as e:
            self._connected = False
            return DuetStatus(online=False, state="offline", error=str(e), received=time.time())

    def _read_slow(self):
        self._job = self.read_model("job", SLOW_FLAGS) or {}
        axes = self.read_model("move.axes", SLOW_FLAGS) or []
        self._letters = [a.get("letter", "?") for a in axes]
        self._last_slow = time.monotonic()

    def _build(self, fast: dict, state: str) -> DuetStatus:
        positions = {}
        for i, a in enumerate((fast.get("move") or {}).get("axes") or []):
            letter = a.get("letter") or (self._letters[i] if i < len(self._letters) else None)
            value = a.get("userPosition", a.get("machinePosition"))
            if letter and value is not None:
                positions[letter] = float(value)
        job = dict(self._job)
        job.update(fast.get("job") or {})   # live values win over the older slow ones
        file = job.get("file") or {}
        left = (job.get("timesLeft") or {}).get("file")
        return DuetStatus(
            online=True, state=state, positions=positions,
            file_name=file.get("fileName"), file_size=_int(file.get("size")),
            file_position=_int(job.get("filePosition")),
            duration=_float(job.get("duration")), time_left=_float(left),
            received=time.time())


class DuetPoller:
    """Polls a DuetClient in a background thread; .latest is always the newest status.

    While the board is unreachable it backs off to one try every 2 s, so a powered-off
    Duet doesn't keep the Pi busy.
    """

    def __init__(self, client: DuetClient, interval: float = 0.25,
                 on_status: Callable[[DuetStatus], None] = None):
        self.client = client
        self.interval = interval
        self.on_status = on_status
        self.latest = DuetStatus(error="not polled yet")
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="duet-poller", daemon=True)

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=5)
        self.client.disconnect()

    def _run(self):
        while not self._stop.is_set():
            t0 = time.monotonic()
            st = self.client.status()
            self.latest = st
            if self.on_status:
                try:
                    self.on_status(st)
                except Exception as e:  # a display bug must not stop the polling
                    print(f"on_status failed: {e}", file=sys.stderr)
            wait = self.interval if st.online else max(self.interval, 2.0)
            self._stop.wait(max(0.0, wait - (time.monotonic() - t0)))


def _int(v):
    return None if v is None else int(v)


def _float(v):
    return None if v is None else float(v)


def format_status(st: DuetStatus) -> str:
    """One line of text, for the command line."""
    clock = time.strftime("%H:%M:%S", time.localtime(st.received or time.time()))
    if not st.online:
        return f"{clock}  OFFLINE  {st.error or ''}"
    parts = [clock, f"{st.state:<10s}"]
    if st.file_name:
        frac = st.fraction_read
        pct = f" ({frac * 100:5.1f}%)" if frac is not None else ""
        parts.append(f"{st.file_name.split('/')[-1]} byte {st.file_position}/{st.file_size}{pct}")
    if st.positions:
        parts.append(" ".join(f"{k}{v:.3f}" for k, v in st.positions.items()))
    if st.duration is not None:
        parts.append(f"{st.duration:.0f}s")
    return "  ".join(parts)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Print a Duet board's live status (read-only).")
    ap.add_argument("host", nargs="?", help="board address, e.g. 192.168.1.50 (default: from hmi.toml)")
    ap.add_argument("--password", help="board password (default: from hmi.toml)")
    ap.add_argument("--every", type=float, default=1.0, help="seconds between printed lines")
    ap.add_argument("--config", help="settings file (default: hmi.toml next to this script)")
    a = ap.parse_args(argv)

    from config import DEFAULT_CONFIG, ConfigError, load_config
    try:
        cfg = load_config(a.config or DEFAULT_CONFIG).duet
    except ConfigError as e:
        print(f"ERROR: {e}")
        return 2
    host = a.host or cfg.host
    if not host:
        print("No Duet address: give one (python duet.py 192.168.1.50) or set [duet] host in hmi.toml")
        return 2
    client = DuetClient(host, a.password if a.password is not None else cfg.password, cfg.timeout)
    print(f"Reading {client.base_url} every {a.every}s (Ctrl+C to stop)")
    try:
        while True:
            print(format_status(client.status()), flush=True)
            time.sleep(a.every)
    except KeyboardInterrupt:
        pass
    finally:
        client.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(main())
