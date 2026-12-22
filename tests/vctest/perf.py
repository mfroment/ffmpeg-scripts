"""Performance checks on long sources (the cut cost must not grow with the file or the cut length).

- Cuts near the start, in the middle and near the end of a long file, and a full-length trim:
  same frame/re-encode checks as the cut cases (re-encoding bounded to the stubs).
- Whole-file packet scans: a scan without -read_intervals reads the entire file for mkv (no packet
  index): minutes on multi-hour files. None may happen, including in edge cases. Counted by tracing
  the script with bash -x (no instrumentation needed in the script).
- Timings are reported; seek cost must not depend on where in the file the cut is.
"""

import time

from . import cases, ffm


def make_cases(src):
    d, st0 = src.duration, src.st0
    res = []
    for name, s, e in [("near-start", 10.3, 20.7), ("middle", d / 2 - 5.2, d / 2 + 5.2),
                       ("near-end", d - 20.7, d - 10.3), ("trim-4s-each-end", 4, d - 4)]:
        res.append(cases.Case(src, name, f"{s:.6f}", f"{e:.6f}", s, e))
    return res


def scan_checks(src, out_dir):
    """(name, ok, detail) for edge cases that must never trigger a whole-file packet scan."""
    d = src.duration
    last_kf = src.keyframes()[-1][0] - src.st0
    tests = [
        ("short cut near the end", f"{d - 20.7:.6f}", f"{d - 10.3:.6f}", 0),
        ("end far past the end", f"{d - 20.7:.6f}", "99999", 0),
        ("start inside the last GOP", f"{last_kf + 1.5 * src.fdur:.6f}", "99999", 0),
        ("start past the end (must fail fast)", "99000", "99999", 1),
    ]
    res = []
    for name, s, e, want_rc in tests:
        out = f"{out_dir}/scan.{src.name}"
        t0 = time.time()
        p = ffm.run(["bash", "-x", cases.SCRIPT, s, e, src.path, out], timeout=1800)
        el = time.time() - t0
        scans = [l for l in p.stderr.splitlines()
                 if l.lstrip("+ ").startswith("ffprobe -v quiet") and "-read_intervals" not in l]
        rc_ok = (p.returncode == 0) == (want_rc == 0)
        res.append((f"{src.name}: {name}", rc_ok and not scans,
                    f"{len(scans)} whole-file scans, exit {p.returncode}, {el:.1f}s"))
    return res
