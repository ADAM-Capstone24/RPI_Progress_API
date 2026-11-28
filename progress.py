"""Progress tracker: live Duet status + the job file -> where we are in the DSIF toolpath.

The two inputs:
  * the job file (<part>_job.json, written by the toolpath pipeline next to the .nc):
    the byte where each point's G1 line starts, the planned tool tips, contours, gaps
  * the Duet's live status (duet.DuetStatus): file position, six axis positions

How the current point is found
------------------------------
1. Window from the file position. The Duet has read up to byte P, so the tools are at
   a point whose line starts before P. They can lag behind by at most the Duet's
   move queue, so the candidates are the last `window` points read.
2. Best match to the live positions. For each candidate i, measure the distance from
   the live tools (all six axes) to the planned segment point i-1 -> point i. The
   closest wins; how far along that segment gives the fraction of the move done.
3. Never backwards. Within one job the point only increases, so noise can't make it
   jump back to an earlier pass over the same spot.

Progress % uses planned machining time (move length / feed), not bytes, and the time
left is stretched by how much slower than planned the real machine has been so far.

Standard library only.
"""

import argparse
import bisect
import json
import math
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

JOB_FORMAT, JOB_VERSION = "dsif-job", 1
RATE_AFTER = 30.0   # s of planned time before the measured speed is trusted for time left

# Phases
OFFLINE = "offline"            # Duet not answering
IDLE = "idle"                  # no job running, nothing finished this session
NO_JOB_FILE = "no_job_file"    # a job is running but there is no job file for it
MISMATCH = "mismatch"          # job file found but it is for a different version of the .nc
APPROACH = "approach"          # tools on their way to the first point
FORMING = "forming"
RETRACT = "retract"            # past the last point, tools leaving the sheet
DONE = "done"                  # the job ended after reaching the last point
STOPPED = "stopped"            # the job ended early (cancelled, or an error)


class JobFileError(Exception):
    pass


class Job:
    """A loaded job file, with a few things worked out once for fast lookups."""

    def __init__(self, data: dict, path=None):
        if data.get("format") != JOB_FORMAT:
            raise JobFileError(f"{path or 'data'} is not a DSIF job file")
        if data.get("version") != JOB_VERSION:
            raise JobFileError(f"{path}: job-file version {data.get('version')}, expected {JOB_VERSION}")
        self.path = Path(path) if path else None
        self.data = data
        self.gcode_file = data["gcode_file"]
        self.gcode_bytes = int(data["gcode_bytes"])
        self.n = int(data["points"])
        self.offsets = data["offsets"]
        self.contour_ends = data["contour_ends"]
        self.z_levels = data.get("z_levels")
        self.top, self.bottom = data.get("top"), data.get("bottom")
        self.gap, self.wall_angle = data.get("gap"), data.get("wall_angle")
        self.axes = data["axes"]
        self.feed = float(data.get("feed") or 300.0)
        if self.top is None and self.bottom is None:
            raise JobFileError(f"{path}: no tool tips in the job file")
        if len(self.offsets) != self.n:
            raise JobFileError(f"{path}: {len(self.offsets)} offsets for {self.n} points")

        # The six (or three) planned coordinates of each point, in one flat tuple.
        self.letters = (list(self.axes["top"]) if self.top else []) + \
                       (list(self.axes["bottom"]) if self.bottom else [])
        tops = self.top or [[]] * self.n
        bots = self.bottom or [[]] * self.n
        self.points = [tuple(t) + tuple(b) for t, b in zip(tops, bots)]

        # Planned seconds to reach each point (point 0, the plunge target, is time 0).
        self.cum_time = [0.0] * self.n
        for i in range(1, self.n):
            self.cum_time[i] = self.cum_time[i - 1] + self.segment_time(i)
        self.total_time = self.cum_time[-1] if self.n else 0.0

    @classmethod
    def load(cls, path):
        path = Path(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise JobFileError(f"cannot read {path}: {e}") from None
        return cls(data, path)

    def segment_time(self, i) -> float:
        """Planned seconds for the move into point i: the longer tool travel / feed."""
        a, b = self.points[i - 1], self.points[i]
        d = max(math.dist(a[:3], b[:3]), math.dist(a[3:], b[3:]) if len(a) > 3 else 0.0)
        return d / self.feed * 60.0

    def contour_of(self, i) -> int:
        """0-based contour index of point i."""
        return min(bisect.bisect_left(self.contour_ends, i), len(self.contour_ends) - 1)

    def matches(self, file_name, file_size) -> tuple[bool, bool]:
        """(same file name, same size) for the file the Duet is running."""
        name = (file_name or "").replace("\\", "/").split("/")[-1]
        return name == self.gcode_file, file_size == self.gcode_bytes


class JobLibrary:
    """Finds the job file for the .nc the Duet is running, in one folder. Caches loads."""

    def __init__(self, folder):
        self.folder = Path(folder)
        self._cache = {}   # path -> (mtime, Job)

    def _load(self, path: Path) -> Optional[Job]:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        hit = self._cache.get(path)
        if hit and hit[0] == mtime:
            return hit[1]
        try:
            job = Job.load(path)
        except JobFileError:
            return None
        self._cache[path] = (mtime, job)
        return job

    def find(self, file_name) -> Optional[Job]:
        """Job file for e.g. "0:/gcodes/part.nc": part_job.json first, then any whose
        gcode_file is part.nc."""
        if not file_name:
            return None
        name = file_name.replace("\\", "/").split("/")[-1]
        direct = self._load(self.folder / f"{Path(name).stem}_job.json")
        if direct and direct.gcode_file == name:
            return direct
        for p in sorted(self.folder.glob("*_job.json")):
            job = self._load(p)
            if job and job.gcode_file == name:
                return job
        return direct  # name differs inside the file; reported as a mismatch


@dataclass
class Progress:
    """Everything the screen shows. to_dict() gives JSON-ready values."""
    phase: str = IDLE
    stale: bool = False             # data is old (Duet offline); show it greyed out
    message: str = ""
    duet_state: str = "offline"
    job_name: Optional[str] = None
    job_id: Optional[str] = None    # changes when a different job file is in use
    points: int = 0
    contours: int = 0
    point: Optional[int] = None     # 0-based index of the point the tools are moving to
    segment_fraction: float = 0.0   # 0..1 along the move into `point`
    contour: Optional[int] = None   # 1-based
    z: Optional[float] = None       # slice Z of the current contour
    fraction: float = 0.0           # 0..1 of planned machining time
    file_fraction: Optional[float] = None
    gap: Optional[float] = None     # planned gap at the current point, mm
    wall_angle: Optional[float] = None
    planned_top: Optional[list] = None
    planned_bottom: Optional[list] = None
    live_top: Optional[list] = None
    live_bottom: Optional[list] = None
    deviation: Optional[float] = None   # mm from the live tools to the planned path
    off_path: bool = False
    elapsed: Optional[float] = None     # s, from the Duet
    time_left: Optional[float] = None   # s, our estimate
    updated: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return asdict(self)


class Tracker:
    """Feed it DuetStatus snapshots with update(); it returns a Progress each time."""

    def __init__(self, library: JobLibrary = None, job: Job = None, window=128, off_path_mm=1.0):
        if library is None and job is None:
            raise ValueError("give a JobLibrary or a Job")
        self.library = library
        self.fixed_job = job
        self.window = window
        self.off_path_mm = off_path_mm
        self.last = Progress()
        self.current_job: Optional[Job] = None   # the job last followed (kept after it ends)
        self._reset()

    @staticmethod
    def job_id(job: Job) -> str:
        return f"{job.gcode_file}:{job.gcode_bytes}:{job.data.get('created', '')}"

    def _reset(self):
        self._job_key = None
        self._point = None          # highest point reached (never decreases within a job)
        self._rate_start = None     # (elapsed, planned) when forming was first seen

    # ---- main entry -------------------------------------------------------------
    def update(self, st) -> Progress:
        if not st.online:
            p = Progress(**{**self.last.to_dict(), "stale": True, "updated": time.time()})
            p.phase, p.duet_state = OFFLINE, "offline"
            p.message = f"Duet offline: {st.error}" if st.error else "Duet offline"
            self.last = p
            return p

        if not st.file_name:  # no job running
            p = self._finished_or_idle(st)
        else:
            p = self._running(st)
        self.last = p
        return p

    def _finished_or_idle(self, st) -> Progress:
        prev = self.last
        if prev.phase in (APPROACH, FORMING, RETRACT, DONE, STOPPED) and prev.job_name:
            # Finished = it got to the end. Besides seeing the last point or the retract,
            # count it finished if the Duet had read the whole file: then only the moves
            # in its queue were left, so a missed last poll doesn't look like a cancel.
            ended_ok = prev.phase in (RETRACT, DONE) or (
                prev.point is not None and prev.point >= prev.points - 1) or (
                prev.file_fraction is not None and prev.file_fraction >= 0.999)
            p = Progress(**{**prev.to_dict(), "updated": time.time(), "stale": False})
            p.phase = DONE if ended_ok else STOPPED
            p.duet_state = st.state
            p.fraction = 1.0 if ended_ok else prev.fraction
            p.time_left = 0.0 if ended_ok else None
            p.message = (f"Finished {prev.job_name}" if ended_ok else
                         f"{prev.job_name} stopped at point {prev.point}, contour {prev.contour}/{prev.contours}")
            self._reset()
            return p
        self._reset()
        return Progress(phase=IDLE, duet_state=st.state, message=f"Duet {st.state}, no job running")

    def _running(self, st) -> Progress:
        job = self.fixed_job or self.library.find(st.file_name)
        base = dict(duet_state=st.state, job_name=st.file_name.split("/")[-1],
                    elapsed=st.duration, file_fraction=st.fraction_read)
        if job is None:
            return Progress(phase=NO_JOB_FILE, message=f"No job file for {base['job_name']} "
                            f"(send {Path(base['job_name']).stem}_job.json to the Pi)", **base)
        name_ok, size_ok = job.matches(st.file_name, st.file_size)
        if not (name_ok and size_ok):
            return Progress(phase=MISMATCH, message=f"{job.path.name if job.path else 'job file'} "
                            f"does not match {base['job_name']} on the Duet (regenerated? resend both)",
                            **base)

        key = (job.gcode_file, job.gcode_bytes, id(job))
        if key != self._job_key:
            self._reset()
            self._job_key = key
        self.current_job = job

        live = [st.positions.get(a) for a in job.letters]
        have_live = all(v is not None for v in live)
        i, frac, dev, read = self._locate(job, st.file_position, live if have_live else None)

        p = Progress(job_name=base["job_name"], job_id=self.job_id(job),
                     points=job.n, contours=len(job.contour_ends),
                     duet_state=st.state, elapsed=st.duration, file_fraction=st.fraction_read)
        if have_live:
            k = len(job.axes["top"]) if job.top else 0
            p.live_top = live[:k] if job.top else None
            p.live_bottom = live[k:] if job.bottom else None

        off = dev is not None and dev > self.off_path_mm
        if i is None or (off and self._point is None):
            # Nothing of the toolpath read yet, or the tools haven't reached it yet
            # (rapids and plunge): approaching the start.
            p.phase, p.point, p.message = APPROACH, None, "Moving to the start"
            p.time_left = job.total_time
            return p
        if off and read == job.n - 1:
            # The last point has been read and the tools have left the path: retracting.
            p.phase, p.message = RETRACT, "Toolpath complete, retracting"
            i, frac = job.n - 1, 1.0
        else:
            p.phase = FORMING
        self._point = i if self._point is None else max(self._point, i)

        k = job.contour_of(i)
        p.point, p.segment_fraction, p.contour = i, frac, k + 1
        p.z = job.z_levels[k] if job.z_levels else None
        p.gap = job.gap[i] if job.gap else None
        p.wall_angle = job.wall_angle[i] if job.wall_angle else None
        p.planned_top = job.top[i] if job.top else None
        p.planned_bottom = job.bottom[i] if job.bottom else None
        p.deviation = dev
        p.off_path = p.phase == FORMING and dev is not None and dev > self.off_path_mm

        planned_now = job.cum_time[i - 1] + frac * job.segment_time(i) if i > 0 else 0.0
        if p.phase == RETRACT:
            planned_now = job.total_time
        p.fraction = planned_now / job.total_time if job.total_time > 0 else 0.0
        p.time_left = self._time_left(job, planned_now, st.duration, p.phase)
        if p.phase == FORMING:
            p.message = (f"Contour {p.contour}/{p.contours}" + (f", Z {p.z:.2f}" if p.z is not None else "")
                         + (" - TOOLS OFF THE PLANNED PATH" if p.off_path else ""))
        return p

    # ---- the matching -----------------------------------------------------------
    def _locate(self, job: Job, file_position, live):
        """(point, fraction along the move into it, deviation mm, last point read).
        point is None when no point's line has been read yet."""
        if file_position is None:
            return None, 0.0, None, -1
        read = bisect.bisect_right(job.offsets, file_position - 1) - 1  # last point line started
        if read < 0:
            return None, 0.0, None, read
        lo = max(0, read - self.window)
        if self._point is not None:
            if self._point > read:     # the file restarted under us
                self._reset()
            else:
                lo = max(lo, self._point)
        if live is None:  # no positions: assume the tools are at the last line read
            return read, 1.0, None, read

        best = (math.inf, read, 1.0)
        for i in range(lo, read + 1):
            if i == 0:
                d, t = math.dist(live, job.points[0]), 1.0
            else:
                d, t = _segment_distance(live, job.points[i - 1], job.points[i])
            if d < best[0] - 1e-9:   # strict: on a tie keep the earlier point
                best = (d, i, t)
        d, i, t = best
        return i, t, d, read

    def _time_left(self, job, planned_now, elapsed, phase):
        remaining = max(0.0, job.total_time - planned_now)
        if elapsed is None or phase != FORMING:
            return remaining
        if self._rate_start is None:
            self._rate_start = (elapsed, planned_now)
            return remaining
        e0, p0 = self._rate_start
        done = planned_now - p0
        if done < RATE_AFTER or elapsed <= e0:
            return remaining
        return remaining * (elapsed - e0) / done


def _segment_distance(p, a, b):
    """Distance from p to the segment a-b (any number of dimensions) and how far along it."""
    ab = [y - x for x, y in zip(a, b)]
    ap = [y - x for x, y in zip(a, p)]
    L2 = sum(c * c for c in ab)
    t = 1.0 if L2 == 0 else max(0.0, min(1.0, sum(u * v for u, v in zip(ap, ab)) / L2))
    closest = [x + t * c for x, c in zip(a, ab)]
    return math.dist(p, closest), t


def format_progress(p: Progress) -> str:
    """One line of text, for the command line."""
    if p.phase in (FORMING, APPROACH, RETRACT) and p.point is not None:
        s = (f"{p.phase:<8s} {p.fraction * 100:5.1f}%  point {p.point}/{p.points - 1}  "
             f"contour {p.contour}/{p.contours}")
        if p.z is not None:
            s += f"  Z {p.z:.2f}"
        if p.gap is not None:
            s += f"  gap {p.gap:.3f}"
        if p.wall_angle is not None:
            s += f"  wall {p.wall_angle:.0f}deg"
        if p.deviation is not None:
            s += f"  dev {p.deviation:.3f}mm"
        if p.time_left is not None:
            s += f"  left {p.time_left / 60:.1f} min"
        return s + ("  OFF PATH" if p.off_path else "")
    return f"{p.phase:<8s} {p.message}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Print live DSIF job progress (read-only).")
    ap.add_argument("host", nargs="?", help="Duet address (default: from hmi.toml)")
    ap.add_argument("--job", help="job file to use (default: look in [jobs] folder for the running file)")
    ap.add_argument("--jobs", help="folder of job files (default: from hmi.toml)")
    ap.add_argument("--every", type=float, default=1.0, help="seconds between printed lines")
    ap.add_argument("--config", help="settings file (default: hmi.toml next to this script)")
    a = ap.parse_args(argv)

    from config import DEFAULT_CONFIG, ConfigError, load_config
    from duet import DuetClient
    try:
        cfg = load_config(a.config or DEFAULT_CONFIG)
    except ConfigError as e:
        print(f"ERROR: {e}")
        return 2
    host = a.host or cfg.duet.host
    if not host:
        print("No Duet address: give one or set [duet] host in hmi.toml")
        return 2
    try:
        job = Job.load(a.job) if a.job else None
    except JobFileError as e:
        print(f"ERROR: {e}")
        return 2
    library = None if job else JobLibrary(a.jobs or cfg.jobs.folder)
    tracker = Tracker(library, job, cfg.jobs.window, cfg.jobs.off_path_mm)
    client = DuetClient(host, cfg.duet.password, cfg.duet.timeout)
    print(f"Following {client.base_url}" + (f" with {Path(a.job).name}" if job else
                                             f", job files from {library.folder}") + " (Ctrl+C to stop)")
    try:
        while True:
            # Poll at the normal rate so the tracker sees every step, print less often.
            t_end = time.monotonic() + a.every
            while True:
                p = tracker.update(client.status())
                if time.monotonic() >= t_end:
                    break
                time.sleep(cfg.duet.poll_interval)
            print(time.strftime("%H:%M:%S  ") + format_progress(p), flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        client.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(main())
