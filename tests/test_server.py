"""server.py: the HMI server against the fake Duet."""

import csv
import json
import time
import urllib.error
import urllib.request

import pytest

import server
from config import ControlsConfig, DuetConfig, HmiConfig, JobsConfig, LogConfig, ServerConfig
from conftest import make_job
from fake_duet import plan_moves
from progress import DONE, FORMING


def get(url, data=None):
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def wait_for(fn, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.05)
    raise AssertionError("timed out")


@pytest.fixture
def hmi(fake, gcode, tmp_path):
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / "square_job.json").write_text(json.dumps(make_job(gcode)))
    moves = plan_moves(gcode)
    fake.frozen_time = moves[8].start + moves[8].duration / 2   # forming, mid-job
    cfg = HmiConfig(duet=DuetConfig(host=fake.url, poll_interval=0.05),
                    jobs=JobsConfig(folder=jobs), server=ServerConfig(host="127.0.0.1", port=0),
                    log=LogConfig(folder=tmp_path / "logs"), controls=ControlsConfig())
    svc = server.HmiService(cfg)
    svc.url = svc.start()
    wait_for(lambda: svc.progress.phase == FORMING)
    yield svc
    svc.stop()


def test_status(hmi):
    code, body = get(hmi.url + "/api/status")
    p = json.loads(body)
    assert code == 200 and p["phase"] == FORMING and p["job_name"] == "square.nc"
    assert p["point"] is not None and p["job_id"].startswith("square.nc:")
    assert p["controls"] is False and abs(p["server_time"] - time.time()) < 5


def test_job_path_for_drawing(hmi):
    code, body = get(hmi.url + "/api/job")
    job = json.loads(body)
    assert code == 200 and job["points"] == 20 and len(job["top"]) == 20 and len(job["bottom"]) == 20
    assert job["top"][1] == [2.0, 0.0] and job["bounds"] == [0.0, 0.0, 8.0, 6.0]
    assert job["job_id"] == json.loads(get(hmi.url + "/api/status")[1])["job_id"]


def test_live_event_stream(hmi, fake, gcode):
    moves = plan_moves(gcode)
    with urllib.request.urlopen(hmi.url + "/api/events", timeout=5) as r:
        assert r.headers["Content-Type"] == "text/event-stream"
        assert wait_for(lambda: hmi.page_count == 1)

        def next_event():
            while True:
                line = r.readline().decode().strip()
                if line.startswith("data: "):
                    return json.loads(line[6:])

        first = next_event()
        assert first["phase"] == FORMING
        fake.frozen_time = moves[15].start + moves[15].duration / 2   # the machine moves on
        for _ in range(50):
            later = next_event()
            if later["point"] > first["point"]:
                break
        assert later["point"] > first["point"]
    wait_for(lambda: hmi.page_count == 0)   # closing the page unsubscribes it


def test_command_hook_is_off(hmi):
    code, body = get(hmi.url + "/api/command", data=b'{"command": "pause"}')
    assert code == 403 and "switched off" in json.loads(body)["error"]
    # Switching it on is not enough: no commands exist yet.
    hmi.cfg.controls.enabled = True
    code, body = get(hmi.url + "/api/command", data=b'{"command": "pause"}')
    assert code == 501 and "not implemented" in json.loads(body)["error"]
    assert get(hmi.url + "/api/command", data=b"not json")[0] == 400


def test_serves_the_page_and_nothing_else(hmi):
    code, body = get(hmi.url + "/")
    assert code == 200 and b"hmi.js" in body and b'id="hand"' in body
    code, body = get(hmi.url + "/hmi.js")
    assert code == 200 and b"EventSource" in body
    assert get(hmi.url + "/hmi.css")[0] == 200
    for bad in ("/../config.py", "/%2e%2e/config.py", "/..%2fhmi.toml", "/nope.html"):
        assert get(hmi.url + bad)[0] == 404, bad


def test_position_log(hmi, fake, gcode):
    moves = plan_moves(gcode)
    for m in moves[9:-1]:                     # run on to the end of the toolpath...
        fake.frozen_time = m.start + m.duration / 2
        time.sleep(0.06)
    fake.frozen_time = 1e6                    # ...and finish
    wait_for(lambda: hmi.progress.phase == DONE)
    logs = list((hmi.cfg.log.folder).glob("square_*.csv"))
    assert len(logs) == 1 and hmi.log._file is None          # closed when the job ended
    rows = list(csv.DictReader(logs[0].open()))
    assert len(rows) > 5 and rows[0].keys() >= {"X", "W", "point", "deviation_mm"}
    forming = [r for r in rows if r["phase"] == FORMING]
    assert forming and all(float(r["deviation_mm"]) < 1e-3 for r in forming)
    points = [int(r["point"]) for r in forming]
    assert points == sorted(points)


def test_without_a_duet_address(tmp_path):
    cfg = HmiConfig(jobs=JobsConfig(folder=tmp_path), server=ServerConfig(host="127.0.0.1", port=0),
                    log=LogConfig(enabled=False), duet=DuetConfig(poll_interval=0.05))
    svc = server.HmiService(cfg)
    url = svc.start()
    try:
        wait_for(lambda: svc.progress.phase == "offline")
        p = json.loads(get(url + "/api/status")[1])
        assert "no Duet address" in p["message"] and get(url + "/api/job")[0] == 404
    finally:
        svc.stop()
