"""duet.py (the read-only client) against fake_duet.py, plus config.py."""

import socket
import time

import pytest

from config import ConfigError, load_config
from duet import DuetClient, DuetPoller, format_status
from fake_duet import AXES, plan_moves


def test_fake_plans_moves_at_the_programmed_feeds(gcode):
    moves = plan_moves(gcode)
    # G0 to safe Z, plunge, 19 moves, retract. The "G0 over the start" line is skipped:
    # the test path starts at X0 Y0, so it doesn't move anything.
    assert len(moves) == 1 + 1 + 19 + 1
    assert moves[0].duration == pytest.approx(100 / 3000 * 60)  # rapid, 100 mm
    plunge = moves[1]
    # Top tool Z 100 -> -1 (101 mm) is longer than bottom W -100 -> -12 (88 mm); 150 mm/min.
    assert plunge.duration == pytest.approx(101 / 150 * 60)
    first = moves[2]
    assert first.duration == pytest.approx(2.0 / 600 * 60)   # 2 mm at 600 mm/min
    assert all(gcode[m.line_end - 1:m.line_end] == b"\n" for m in moves)


def test_reads_a_running_job(fake, gcode):
    moves = plan_moves(gcode)
    k = 8
    fake.frozen_time = moves[k].start + moves[k].duration / 2   # halfway through move k
    st = DuetClient(fake.url).status()

    assert st.online and st.state == "processing" and st.job_running
    assert st.file_name == "0:/gcodes/square.nc" and st.file_size == len(gcode)
    assert list(st.positions) == list(AXES)                      # letters found by index
    mid = [(a + b) / 2 for a, b in zip(moves[k].p0, moves[k].p1)]
    assert [st.positions[a] for a in AXES] == pytest.approx(mid, abs=1e-3)
    # The file has been read further than the tools have got (look-ahead).
    assert st.file_position == moves[k + fake.lookahead].line_end > moves[k].line_end
    assert 0 < st.fraction_read < 1
    assert st.duration == pytest.approx(fake.frozen_time)
    assert "processing" in format_status(st) and "square.nc" in format_status(st)


def test_idle_after_the_job_ends(fake):
    fake.frozen_time = 1e6
    st = DuetClient(fake.url).status()
    assert st.online and st.state == "idle" and not st.job_running
    assert st.file_name is None and st.file_position is None
    assert st.positions["Z"] == pytest.approx(100.0)            # retracted


def test_notices_a_new_job_straight_away(fake, gcode):
    client = DuetClient(fake.url)
    fake.frozen_time = plan_moves(gcode)[-3].start
    assert client.status().file_name == "0:/gcodes/square.nc"
    fake.start_job(gcode, "0:/gcodes/second.nc")
    fake.frozen_time = 0.5
    st = client.status()   # file position went backwards -> file name re-read at once
    assert st.file_name == "0:/gcodes/second.nc"


def test_wrong_password(gcode):
    from fake_duet import FakeDuet
    f = FakeDuet(gcode, password="secret")
    url = f.serve()
    try:
        st = DuetClient(url, password="wrong").status()
        assert not st.online and "wrong board password" in st.error
        assert DuetClient(url, password="secret").status().online
    finally:
        f.stop()


def test_reconnects_after_the_board_forgets_the_session(fake):
    client = DuetClient(fake.url)
    assert client.status().online
    fake.sessions.clear()          # e.g. the Duet rebooted
    assert client.status().online


def test_offline_board():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                      # nothing listens on this port now
    t0 = time.monotonic()
    st = DuetClient(f"127.0.0.1:{port}", timeout=1.0).status()
    assert not st.online and st.state == "offline" and "cannot reach" in st.error
    assert time.monotonic() - t0 < 3
    assert "OFFLINE" in format_status(st)


def test_poller_keeps_the_latest_status(fake):
    fake.frozen_time = None        # let the clock run
    fake.speed = 5.0
    seen = []
    poller = DuetPoller(DuetClient(fake.url), interval=0.05, on_status=seen.append).start()
    try:
        deadline = time.monotonic() + 5
        while len(seen) < 5 and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        poller.stop()
    assert len(seen) >= 5 and poller.latest is seen[-1] and poller.latest.online
    assert fake.sessions == set()  # stop() disconnected


def test_config(tmp_path):
    cfg = tmp_path / "hmi.toml"
    cfg.write_text("")
    d = load_config(cfg).duet
    assert d.host == "" and d.poll_interval == 0.25 and d.timeout == 2.0
    cfg.write_text('[duet]\nhost = " 192.168.1.50 "\npoll_interval = 0.5\n')
    d = load_config(cfg).duet
    assert d.host == "192.168.1.50" and d.poll_interval == 0.5
    cfg.write_text("[duet]\npoll_interval = 0.01\n")
    with pytest.raises(ConfigError, match="poll_interval"):
        load_config(cfg)
    load_config()   # the real hmi.toml next to the code must parse
