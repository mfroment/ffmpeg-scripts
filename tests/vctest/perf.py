"""Performance checks on long sources (the cut cost must not grow with the file or the cut length).

- Cuts near the start, in the middle and near the end of a long file, and a full-length trim:
  same frame/re-encode checks as the cut cases (re-encoding bounded to the stubs).
- Whole-file packet scans: a scan without -read_intervals reads the entire file for mkv (no packet
  index): minutes on multi-hour files. None may happen, including in edge cases. Counted by tracing
  the script with bash -x (no instrumentation needed in the script).
- Timings: cuts of the same length near the start, in the middle and near the end must cost about
  the same (the slowest at most MAX_RATIO times the fastest): seek cost must not depend on where in
  the file the cut is. (On a 4-min file this only catches gross regressions: a whole-file scan costs
  little there, which is what the scan count is for.) The cuts run one at a time, for fair timings.
"""

import re
import time

from . import cases, ffm

MAX_RATIO = 2.0
# A packet- or frame-level read (the ffprobe options that make it read the stream, however the
# command is spelled); without -read_intervals it reads the whole file.
_READS = re.compile(r"-show_packets|-show_frames|-count_packets|-count_frames|\bpacket=|\bframe=")


def make_cases(src):
    d, st0 = src.duration, src.st0
    res = []
    last = src.pts[-1] - st0
    for name, s, e in [("near-start", 10.3, 20.7), ("middle", d / 2 - 5.2, d / 2 + 5.2),
                       ("near-end", d - 20.7, d - 10.3), ("trim-4s-each-end", 4, d - 4),
                       # The last frame: no frame after it, the searches must still find its keyframe
                       # (else: the whole range re-encoded, or the stub decoded from the file's start).
                       ("all-but-last-frame", 4, last), ("last-frame-only", last, None)]:
        res.append(cases.Case(src, name, f"{s:.6f}", f"{e:.6f}" if e is not None else "99999", s,
                              e if e is not None else d + 100))
    return res


# A stub re-encode may start decoding at most this long before its start (one GOP, with margin).
MAX_PREROLL = 60


def scan_checks(src, out_dir):
    """(name, ok, detail) for edge cases that must never trigger a whole-file packet scan, nor a
    re-encode decoding from far before its start (e.g. from the file's start, when the keyframe before
    the stub isn't found: on a 4-min file that is still quick, on a 4-hour one it isn't)."""
    d = src.duration
    last_kf = src.keyframes()[-1][0] - src.st0
    tests = [
        ("short cut near the end", f"{d - 20.7:.6f}", f"{d - 10.3:.6f}", 0),
        ("end far past the end", f"{d - 20.7:.6f}", "99999", 0),
        ("start inside the last GOP", f"{last_kf + 1.5 * src.fdur:.6f}", "99999", 0),
        ("start past the end (must fail fast)", "99000", "99999", 1),
        ("last frame only", f"{src.pts[-1] - src.st0:.6f}", "99999", 0),
        ("end on the last frame", "4", f"{src.pts[-1] - src.st0:.6f}", 0),
    ]
    res = []
    for name, s, e, want_rc in tests:
        out = f"{out_dir}/scan.{src.name}"
        t0 = time.time()
        p = ffm.run(["bash", "-x", cases.SCRIPT, s, e, src.path, out], timeout=1800)
        el = time.time() - t0
        scans = [l for l in p.stderr.splitlines()
                 if re.match(r"\++ ffprobe ", l) and _READS.search(l) and "-read_intervals" not in l]
        rc_ok = (p.returncode == 0) == (want_rc == 0)
        # Each stub re-encode's seek position and own start (reencode() in the script: ffmpeg
        # -noautorotate ... -ss <position> ... trim=start=<raw time>).
        stubs = [(float(m.group(1)), float(m.group(2)) - src.st0) for l in p.stderr.splitlines()
                 if (m := re.match(r"\++ ffmpeg .*-noautorotate .*?-ss (\S+) .*?trim=start=([\d.]+)", l))]
        far = [x for x in stubs if x[0] < x[1] - MAX_PREROLL]
        if want_rc == 0 and not stubs:  # every case here re-encodes something: the pattern is outdated
            rc_ok = False
        detail = f"{len(scans)} whole-file scans, exit {p.returncode}, {el:.1f}s"
        if far:
            detail += f"; a re-encode decodes from {far[0][0]:.1f}s for a stub at {far[0][1]:.1f}s"
        if want_rc == 0 and not stubs:
            detail += "; no stub re-encode recognised in the trace (update scan_checks)"
        res.append((f"{src.name}: {name}", rc_ok and not scans and not far, detail))
    return res


def timing_checks(results):
    """(name, ok, detail) per long source, from the perf cut results ({"case", "seconds"})."""
    by_src = {}
    for r in results:
        name, _, kind = r["case"].partition(":")
        if kind in ("near-start", "middle", "near-end"):
            by_src.setdefault(name, {})[kind] = r["seconds"]
    res = []
    for name, t in by_src.items():
        if len(t) < 3:
            continue
        ratio = max(t.values()) / max(min(t.values()), 0.01)
        res.append((f"{name}: same cost near the start, middle, end", ratio <= MAX_RATIO,
                    ", ".join(f"{k} {v:.1f}s" for k, v in t.items()) + f" (ratio {ratio:.2f}, max {MAX_RATIO})"))
    return res
