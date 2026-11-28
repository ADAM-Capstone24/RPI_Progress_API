import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # the RPI_Software_ADAM folder

from fake_duet import FakeDuet  # noqa: E402


def make_gcode(n=20, feed=600):
    """A small program shaped like the toolpath pipeline's output: a square at Z -1."""
    pts = [(i % 5 * 2.0, i // 5 * 2.0) for i in range(n)]
    lines = ["(test toolpath)", "G21 G90 G94", "G0 Z100.0000 W-100.0000",
             f"G0 X{pts[0][0]:.4f} Y{pts[0][1]:.4f} Z100.0000 U{pts[0][0]:.4f} V{pts[0][1]:.4f} W-100.0000",
             f"G1 X{pts[0][0]:.4f} Y{pts[0][1]:.4f} Z-1.0000 U{pts[0][0]:.4f} V{pts[0][1]:.4f} W-12.0000 F150.0000"]
    for i, (x, y) in enumerate(pts[1:]):
        lines.append(f"G1 X{x:.4f} Y{y:.4f} Z-1.0000 U{x:.4f} V{y:.4f} W-12.0000" + (f" F{feed:.4f}" if i == 0 else ""))
    x, y = pts[-1]
    lines += [f"G1 X{x:.4f} Y{y:.4f} Z100.0000 U{x:.4f} V{y:.4f} W-100.0000 F150.0000", "M2"]
    return ("\n".join(lines) + "\n").encode()


def make_job(gcode: bytes, name="square.nc", contour_size=5, feed=600.0):
    """A job file (as a dict) for G-code shaped like the pipeline's: every G1 line from
    the plunge up to (not including) the final retract is one toolpath point."""
    offsets, top, bot, pos = [], [], [], 0
    for raw in gcode.split(b"\n"):
        line = raw.decode()
        if line.startswith("G1 "):
            w = {t[0]: float(t[1:]) for t in line.split()[1:]}
            offsets.append(pos)
            top.append([w["X"], w["Y"], w["Z"]])
            bot.append([w["U"], w["V"], w["W"]])
        pos += len(raw) + 1
    offsets, top, bot = offsets[:-1], top[:-1], bot[:-1]   # drop the retract
    n = len(offsets)
    ends = list(range(contour_size - 1, n, contour_size))
    if ends[-1] != n - 1:
        ends.append(n - 1)
    return {"format": "dsif-job", "version": 1, "gcode_file": name, "gcode_bytes": len(gcode),
            "axes": {"top": ["X", "Y", "Z"], "bottom": ["U", "V", "W"]},
            "feed": feed, "approach_feed": 150.0, "points": n, "offsets": offsets,
            "contour_ends": ends, "z_levels": [-1.0 - 0.5 * k for k in range(len(ends))],
            "top": top, "bottom": bot, "gap": [0.5 + 0.01 * i for i in range(n)],
            "wall_angle": [45.0] * n}


@pytest.fixture
def gcode():
    return make_gcode()


@pytest.fixture
def fake(gcode):
    f = FakeDuet(gcode, name="0:/gcodes/square.nc")
    f.frozen_time = 0.0
    f.url = f.serve()
    yield f
    f.stop()
