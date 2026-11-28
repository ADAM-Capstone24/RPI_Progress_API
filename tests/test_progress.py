"""progress.py: live status + job file -> current point, contour, phase."""

import json
import os
from pathlib import Path

import pytest

from conftest import make_job
from duet import DuetClient, DuetStatus
from fake_duet import FakeDuet, plan_moves
from progress import (APPROACH, DONE, FORMING, IDLE, MISMATCH, NO_JOB_FILE, OFFLINE, RETRACT,
                      STOPPED, Job, JobFileError, JobLibrary, Tracker, format_progress)

TEST_PART = (Path(__file__).resolve().parents[2] / "Software_ADAM" / "test_parts"
             / "AMPL_Test_Sheet1_DSIF")


def status(job: Job, i, frac=1.0, shift=0.0, **kw):
    """A DuetStatus with the tools `frac` of the way along the move into point i."""
    a = job.points[max(i - 1, 0)]
    b = job.points[i]
    pos = [x + (y - x) * frac for x, y in zip(a, b)]
    pos[1] += shift   # top tool Y
    read = job.offsets[min(i + 8, job.n - 1)] + 3   # the Duet reads ahead
    d = dict(online=True, state="processing", positions=dict(zip(job.letters, pos)),
             file_name="0:/gcodes/" + job.gcode_file, file_size=job.gcode_bytes,
             file_position=read, duration=job.cum_time[i])
    d.update(kw)
    return DuetStatus(**d)


@pytest.fixture
def job(gcode):
    return Job(make_job(gcode))


def expected_point(data: bytes, offsets, move):
    """Which toolpath point the fake is moving to (None outside the toolpath)."""
    start = data.rfind(b"\n", 0, move.line_end - 1) + 1
    return offsets.index(start) if start in offsets else None


def follow_job(fake, data, job, every=1):
    """Sample the fake halfway through every `every`-th move; yield (expected, Progress)."""
    client, tracker = DuetClient(fake.url), Tracker(job=job)
    moves = plan_moves(data)
    picked = moves[::every] + [m for m in moves[-3:] if m not in moves[::every]]  # always the end
    for m in picked:
        fake.frozen_time = m.start + m.duration / 2
        yield expected_point(data, job.offsets, m), tracker.update(client.status())


def check_follow(samples, job):
    phases, last_fraction = [], -1.0
    for want, p in samples:
        phases.append(p.phase)
        if p.phase == FORMING:
            assert p.point == want, f"tracker says point {p.point}, the fake is moving to {want}"
            assert abs(p.segment_fraction - 0.5) < 0.02
            assert p.deviation < 1e-3 and not p.off_path
            assert p.fraction >= last_fraction
            last_fraction = p.fraction
            assert p.contour == job.contour_of(p.point) + 1
        elif p.phase == APPROACH:
            assert want in (None, 0)          # rapids or the plunge
        else:
            assert p.phase == RETRACT and want is None
    # approach first, then forming, then retract: in that order, each at least once
    order = [ph for k, ph in enumerate(phases) if k == 0 or phases[k - 1] != ph]
    assert order == [APPROACH, FORMING, RETRACT]


def test_follows_a_whole_job(fake, gcode, job):
    check_follow(follow_job(fake, gcode, job), job)


@pytest.mark.skipif(not (TEST_PART / "AMPL_Test_Sheet1_job.json").exists(),
                    reason="test part outputs not generated")
def test_follows_the_real_test_part():
    data = (TEST_PART / "AMPL_Test_Sheet1.nc").read_bytes()
    job = Job.load(TEST_PART / "AMPL_Test_Sheet1_job.json")
    fake = FakeDuet(data, name="0:/gcodes/AMPL_Test_Sheet1.nc")
    fake.url = fake.serve()
    try:
        check_follow(follow_job(fake, data, job, every=37), job)
    finally:
        fake.stop()


def test_halfway_through_a_move(job):
    p = Tracker(job=job).update(status(job, 7, frac=0.5))
    assert p.phase == FORMING and p.point == 7 and p.segment_fraction == pytest.approx(0.5)
    expected = (job.cum_time[6] + 0.5 * job.segment_time(7)) / job.total_time
    assert p.fraction == pytest.approx(expected)
    assert p.contour == 2 and p.z == -1.5 and p.gap == pytest.approx(0.57)
    assert p.planned_top == job.top[7] and len(p.live_bottom) == 3
    assert "contour 2/4" in format_progress(p)


def test_never_goes_backwards(job):
    t = Tracker(job=job)
    assert t.update(status(job, 12, 0.5)).point == 12
    # Noise / an odd reading near an earlier point must not move progress back.
    assert t.update(status(job, 9, 0.5, file_position=job.offsets[14])).point >= 12


def test_off_the_planned_path(job):
    t = Tracker(job=job)
    t.update(status(job, 5))
    # 1.5 mm sideways (Y) off a move along X: over the 1 mm limit, but still nearer this
    # row than the next one (the test grid's rows are 2 mm apart).
    p = t.update(status(job, 6, 0.5, shift=1.5))
    assert p.phase == FORMING and p.point == 6 and p.off_path
    assert p.deviation == pytest.approx(1.5, abs=0.01)
    assert "OFF THE PLANNED PATH" in p.message


def test_done_and_stopped(job):
    idle = DuetStatus(online=True, state="idle")
    t = Tracker(job=job)
    t.update(status(job, job.n - 1))
    p = t.update(idle)
    assert p.phase == DONE and p.fraction == 1.0 and p.time_left == 0.0
    assert t.update(idle).phase == DONE          # stays on screen until the next job

    t = Tracker(job=job)
    t.update(status(job, 6, 0.5))
    p = t.update(idle)                           # cancelled part-way
    assert p.phase == STOPPED and p.point == 6 and "stopped at point 6" in p.message

    # The last polls were missed, but the Duet had read the whole file: finished, not cancelled.
    t = Tracker(job=job)
    t.update(status(job, job.n - 4, 0.5, file_position=job.gcode_bytes))
    assert t.update(idle).phase == DONE

    assert Tracker(job=job).update(idle).phase == IDLE


def test_offline_keeps_the_last_position_as_stale(job):
    t = Tracker(job=job)
    t.update(status(job, 10, 0.5))
    p = t.update(DuetStatus(online=False, error="cannot reach"))
    assert p.phase == OFFLINE and p.stale and p.point == 10 and "cannot reach" in p.message


def test_time_left_uses_the_measured_speed(job):
    t = Tracker(job=job)
    t.update(status(job, 1, 0.5, duration=0.0))
    i = 17
    planned = job.cum_time[i - 1] + 0.5 * job.segment_time(i)
    # Pretend the machine took twice the planned time (acceleration on short moves).
    import progress
    old, progress.RATE_AFTER = progress.RATE_AFTER, 0.1
    try:
        p = t.update(status(job, i, 0.5, duration=2 * planned))
    finally:
        progress.RATE_AFTER = old
    start = 0.5 * job.segment_time(1)
    rate = (2 * planned - 0.0) / (planned - start)
    assert p.time_left == pytest.approx((job.total_time - planned) * rate)


def test_job_library(tmp_path, gcode):
    lib = JobLibrary(tmp_path)
    assert lib.find("0:/gcodes/square.nc") is None
    (tmp_path / "square_job.json").write_text(json.dumps(make_job(gcode)))
    job = lib.find("0:/gcodes/square.nc")
    assert job.n == 20 and lib.find("0:/gcodes/square.nc") is job   # cached

    # Found by its gcode_file even if the job file has another name.
    (tmp_path / "renamed_job.json").write_text(json.dumps(make_job(gcode, name="other.nc")))
    assert lib.find("0:/gcodes/other.nc").gcode_file == "other.nc"

    # A rewritten file is reloaded.
    data = make_job(gcode)
    data["feed"] = 1200.0
    path = tmp_path / "square_job.json"
    path.write_text(json.dumps(data))
    os.utime(path, (path.stat().st_atime, path.stat().st_mtime + 5))
    assert lib.find("0:/gcodes/square.nc").feed == 1200.0


def test_no_job_file_and_mismatch(tmp_path, gcode, job):
    t = Tracker(JobLibrary(tmp_path))
    p = t.update(status(job, 3))
    assert p.phase == NO_JOB_FILE and "square_job.json" in p.message
    (tmp_path / "square_job.json").write_text(json.dumps(make_job(gcode)))
    assert t.update(status(job, 3)).phase == FORMING
    # The .nc on the Duet was regenerated (different size) but the job file wasn't resent.
    p = t.update(status(job, 4, file_size=job.gcode_bytes + 10))
    assert p.phase == MISMATCH and "resend both" in p.message


def test_bad_job_files(tmp_path, gcode):
    bad = tmp_path / "x_job.json"
    bad.write_text('{"format": "something"}')
    with pytest.raises(JobFileError, match="not a DSIF job file"):
        Job.load(bad)
    data = make_job(gcode)
    data["offsets"] = data["offsets"][:-1]
    with pytest.raises(JobFileError, match="offsets"):
        Job(data)
