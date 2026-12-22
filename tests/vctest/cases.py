"""Cut cases: run video-cut.sh on a source and verify the result frame by frame.

Cut points are placed relative to each source's actual keyframes, to hit every boundary situation:
on a keyframe, in the "seek blind spot" between a keyframe's DTS and PTS, mid-GOP, one frame
around a keyframe, within one GOP, end past the end of the file, frame-number syntax...

Checks per case:
  exit      the script succeeded (or, for a range holding no frame, refused it cleanly)
  frames    the output holds exactly the source frames displayed in [start, end), in order
            (no missing/duplicated/reordered frame; traced via the frame-number code band)
  decode    the output video decodes without errors (other than those the source itself has)
  timing    frames keep the source's timing: each frame's display time relative to the first one
            matches the source's (within 2.5ms: ms time bases), the video lasts until the end of its
            last frame (within one frame: in VFR, the source's last frame lasts until the next one, cut
            away), and the script's log has no "Non-monotonic DTS" (the muxer squashing decode
            times at a join: the container then misreports frame durations and the total duration)
  reencode  re-encoding stayed minimal: re-encoded frames (decoded md5 differs from the source's;
            stream-copied frames decode bit-identically) <= the frames in the head stub [start, K1)
            plus the tail stub [T, end), as derived from the source's keyframes
  audio     audio present (if the source has some), starting with the video (within 50ms:
            stream-copied audio starts on a packet boundary, e.g. 21ms for AAC) and ending with it;
            for an end past the last video frame: at the end asked for, or at the source audio's own
            end if sooner
  picture   every frame has the source's size and the output keeps the source's rotation flag
            (re-encoded stubs must not be rotated while the copied part keeps the flag)
  metadata  the output keeps the source's title and creation date (if any)
  container for an output extension other than the input's: the output is in that container
  dovi      (Dolby Vision cases) the "Dolby Vision dropped" warning is printed exactly when a stub is
            re-encoded

Dolby Vision can't be generated with ffmpeg, so its path is tested on ordinary HEVC sources with a
copy of the script patched on the fly to believe the source has Dolby Vision (see dovi_script): the
stripping filters then run for real (on streams without Dolby Vision metadata), and the outputs must
pass all the usual checks. Nothing test-only lives in the script itself.
"""

import os
import threading
import time

from . import ffm

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "..", "video-cut.sh")

# Patch forcing the script's Dolby Vision detection on. Must match exactly one line of the script: if
# the detection is rewritten, the Dolby Vision cases fail (ERROR) until this is updated.
DOVI_PATCH = ("\nhas_dovi=0\n", "\nhas_dovi=1\n")
DOVI_WARNING = "Dolby Vision metadata dropped"


def dovi_script(out_dir):
    """Copy of video-cut.sh with Dolby Vision detection forced on (written atomically: parallel cases)."""
    with open(SCRIPT) as f:
        text = f.read()
    old, new = DOVI_PATCH
    if text.count(old) != 1:
        raise RuntimeError(f"can't force Dolby Vision detection: {old.strip()!r} is not exactly once in "
                           "video-cut.sh (update cases.DOVI_PATCH)")
    path = os.path.join(out_dir, "video-cut.dovi.sh")
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w") as f:
        f.write(text.replace(old, new))
    os.replace(tmp, path)
    return path
AUDIO_TOL = 0.05
TIMING_TOL = 0.0025  # 1ms time bases (mkv) round each side: 2ms seen, harmless next to a 16ms+ frame


class Case:
    def __init__(self, src, name, start_arg, end_arg, start_s, end_s):
        self.src, self.name = src, name
        self.start_arg, self.end_arg = start_arg, end_arg
        self.start_s, self.end_s = start_s, end_s  # positions in seconds (from start_time)
        self.expect_fail = False  # the script must refuse this range (exit != 0, no output)
        self.out_ext = None       # output extension, if not the source's
        self.dovi = None          # Dolby Vision case: whether the "dropped" warning is expected

    @property
    def id(self):
        return f"{self.src.name}:{self.name}"


def _f(t):
    return f"{max(t, 0):.6f}"


def make_cases(src):
    """Cut cases for a source, placed relative to its keyframes."""
    pts, fd, st0 = src.pts, src.fdur, src.st0
    pos = lambda t: t - st0
    kfs = src.keyframes()[1:]  # keyframes after the first
    if len(kfs) < 6:
        return []
    a, b = kfs[1], kfs[len(kfs) // 2 + 1]
    last_kf = kfs[-1]
    idx = {round(t, 6): i for i, t in enumerate(pts)}
    ia, ib = idx.get(round(a[0], 6)), idx.get(round(b[0], 6))
    big = src.duration + 100
    cases = []

    def add(name, s, e, sa=None, ea=None):
        cases.append(Case(src, name, sa or _f(s), ea or _f(e), max(s, 0), e))

    add("start-0", 0, pos(b[0]) + 2.5 * fd, sa="0")
    add("on-keyframes", pos(a[0]), pos(b[0]))
    blind = [t for t in pts if a[1] + ffm.EPS < t < a[0] - ffm.EPS]
    if blind:  # B-frame sources: start on the frame just before a keyframe whose DTS precedes it (the
        # part of the blind spot where a plain mp4 seek loses frames; see the mp4-seeks-by-dts probe)
        add("seek-blind-spot", pos(blind[-1]), pos(b[0]) + 3.5 * fd)
    add("mid-gop", pos(a[0]) + 2.5 * fd, pos(b[0]) + 3.5 * fd)
    if ia and ib and ib + 1 < len(pts):
        add("frame-around-keyframes", pos(pts[ia - 1]), pos(pts[ib + 1]))
    add("within-one-gop", pos(a[0]) + 1.5 * fd, pos(a[0]) + 7.5 * fd)
    add("around-one-keyframe", pos(a[0]) - 3.5 * fd, pos(a[0]) + 3.5 * fd)
    add("end-past-eof", pos(b[0]) + 1.5 * fd, big, ea="99999")
    add("whole-file", 0, big, sa="0", ea="99999")
    add("last-gop-to-eof", pos(last_kf[0]) + 1.5 * fd, big, ea="99999")
    if src.cfr and src.fps and ia and ib:
        num, den = src.fps
        add("frame-numbers", 0, 0, sa=f"f{ia + 2}", ea=f"f{ib + 3}")
        cases[-1].start_s, cases[-1].end_s = (ia + 2) * den / num, (ib + 3) * den / num
        if abs(pts[0] - st0) < ffm.EPS:
            add("first-frame-only", 0, den / num, sa="f0", ea="f1")
    # The video can start after the container's start_time (mpegts/mkv: audio first): f0-f1 may then
    # hold no frame. Cut the actual first frame by time too; and check that an empty range fails.
    # Dolby Vision path (HEVC only), with the patched script: stubs re-encoded → stripped + warning;
    # a range re-encoded whole → same; a copy without stubs → kept, no warning.
    if src.codec == "hevc" and src.generated and not src.name.startswith("long_"):
        for name, s_, e_, warn in [("dovi-stubs", pos(a[0]) + 2.5 * fd, pos(b[0]) + 3.5 * fd, True),
                                   ("dovi-reencode-whole", pos(a[0]) + 1.5 * fd, pos(a[0]) + 7.5 * fd, True),
                                   ("dovi-copy-only", 0, big, False)]:
            add(name, s_, e_, ea="99999" if e_ == big else None, sa="0" if s_ == 0 else None)
            cases[-1].dovi = warn
    # An output in another container than the input's (the script's parts stay in the input's).
    add("other-container", pos(a[0]) + 2.5 * fd, pos(b[0]) + 3.5 * fd)
    cases[-1].out_ext = ".mp4" if src.path.endswith(".mkv") else ".mkv"
    # Audio longer than the video: an end between the two ends keeps the audio up to that end.
    a_end = src.audio_end() if src.has_audio else None
    if a_end is not None and a_end - pts[-1] > 1:
        add("end-in-audio-overhang", pos(b[0]) + 1.5 * fd, pos((pts[-1] + a_end) / 2))
    if len(pts) > 1:
        add("first-frame-by-time", pos(pts[0]), pos(pts[1]))
        if pts[0] - st0 > 2 * ffm.EPS:
            add("before-first-frame", 0, pos(pts[0]) - ffm.EPS)
            cases[-1].expect_fail = True
    return cases


def ideal_k1(src, start_abs):
    """First keyframe displayed at/after start (None if none)."""
    return next((p[0] for p in src.packets if p[2] and p[0] >= start_abs - ffm.EPS), None)


def reencode_bound(src, start_abs, end_abs):
    """Frames that must be re-encoded at most, mirroring the strategy: head [start, K1) + tail [T, end),
    with K1/K2 the first/last keyframe in the range (any keyframe: what an ideal cutter could use),
    T the earliest display time among packets decoded from K2 on. Everything if no copyable span."""
    pk, e = src.packets, ffm.EPS
    half = src.fdur / 2
    in_range = [t for t in src.pts if start_abs - e <= t < end_abs - e]
    k1 = ideal_k1(src, start_abs)
    if end_abs > max(src.pts) + e:
        t_cut = float("inf")
    else:
        k2i = max((i for i, p in enumerate(pk) if p[2] and p[0] <= end_abs + e), default=None)
        t_cut = min(p[0] for p in pk[k2i:k2i + 65]) if k2i is not None else None
    if k1 is None or t_cut is None or k1 >= end_abs - half or k1 >= t_cut - half:
        return len(in_range), len(in_range)
    n = sum(1 for t in in_range if t < k1 - e or t >= t_cut - e)
    return n, len(in_range)


def _trace(src, out_ids, exp_idx):
    """Map output frames to source frame indices (presentation order)."""
    res, guess = [], exp_idx[0] if exp_idx else 0
    for k, oid in enumerate(out_ids):
        lo, hi = max(0, guess - 30), min(len(src.ids), guess + 31)
        if src.generated:
            cands = [i for i in range(lo, hi) if src.ids[i] == oid]
            best = min(cands, key=lambda i: abs(i - guess)) if cands else None
        else:
            best = min(range(lo, hi), key=lambda i: sum(abs(x - y) for x, y in zip(oid, src.ids[i])))
        res.append(best)
        guess = (best if best is not None else guess) + 1
    return res


def _describe_mismatch(out_idx, exp_idx):
    if len(out_idx) != len(exp_idx):
        head = f"{len(out_idx)} frames, expected {len(exp_idx)}"
    else:
        head = "frame sequence differs"
    for k in range(max(len(out_idx), len(exp_idx))):
        got = out_idx[k] if k < len(out_idx) else None
        exp = exp_idx[k] if k < len(exp_idx) else None
        if got != exp:
            prev = out_idx[k - 1] if 0 < k <= len(out_idx) else None
            kind = ("missing at the end" if got is None else "extra at the end" if exp is None else
                    "unknown frame" if got is None else "duplicate" if got == prev else
                    "backwards" if prev is not None and got < prev else f"skips {got - exp}" if got > exp else
                    "early")
            return f"{head}; first difference at output #{k}: source #{got}, expected #{exp} ({kind})"
    return head


def run_case(case, out_dir, timeout=900):
    src = case.src
    ext = case.out_ext or os.path.splitext(src.path)[1]
    out = os.path.join(out_dir, f"{src.name}.{case.name}{ext}".replace(os.sep, "_"))
    log = out + ".log"
    t0 = time.time()
    script = dovi_script(out_dir) if case.dovi is not None else SCRIPT
    p = ffm.run(["bash", script, case.start_arg, case.end_arg, src.path, out], timeout=timeout)
    elapsed = time.time() - t0
    with open(log, "w") as f:
        f.write(p.stdout + p.stderr)
    checks = {}
    if case.expect_fail:
        good = p.returncode != 0 and not os.path.exists(out)
        checks["exit"] = (good, "refused: " + "".join(p.stderr.strip().splitlines()[-1:]) if good else
                          f"expected a refusal, got exit {p.returncode}")
        return case, checks, elapsed, out
    checks["exit"] = (p.returncode == 0 and os.path.exists(out),
                      "ok" if p.returncode == 0 else f"exit {p.returncode}: {p.stderr.strip().splitlines()[-1:]}")
    if not checks["exit"][0]:
        return case, checks, elapsed, out

    start_abs, end_abs = case.start_s + src.st0, case.end_s + src.st0
    exp_idx = [i for i, t in enumerate(src.pts) if start_abs - ffm.EPS <= t < end_abs - ffm.EPS]
    out_ids = ffm.frame_codes(out) if src.generated else ffm.frame_thumbs(out)
    out_idx = _trace(src, out_ids, exp_idx)
    frames_ok = out_idx == exp_idx
    checks["frames"] = (frames_ok, f"{len(out_idx)} frames" if frames_ok else _describe_mismatch(out_idx, exp_idx))

    errs = ffm.decode_errors(out, ignore=src.decode_errors())
    checks["decode"] = (not errs, "ok" if not errs else f"{len(errs)} errors, e.g. {errs[0].strip()}")

    if frames_ok and out_idx:
        checks["timing"] = _check_timing(src, out, out_idx, p.stderr)

    if frames_ok:
        out_md5 = ffm.frame_md5s(out)
        n_re = sum(1 for k, i in enumerate(out_idx) if k >= len(out_md5) or out_md5[k] != src.md5[i])
        bound, total = reencode_bound(src, start_abs, end_abs)
        checks["reencode"] = (n_re <= bound, f"{n_re} re-encoded, bound {bound} (of {total})")
        # The "reencode" known limitation (sources.py xfail) is about copying from a keyframe K1
        # that can't be joined onto; it can't show when K1 is the file's first keyframe (no join).
        k1 = ideal_k1(src, start_abs)
        first_kf = next((pk[0] for pk in src.packets if pk[2]), None)
        case.reencode_applicable = bound < total and k1 is not None and abs(k1 - first_kf) > ffm.EPS
    else:
        checks["reencode"] = (None, "skipped (frames differ)")

    if src.has_audio:
        v, a = ffm.stream_span(out, "v:0"), ffm.stream_span(out, "a:0")
        if a is None:
            checks["audio"] = (False, "no audio stream")
        elif end_abs > src.pts[-1] + ffm.EPS and exp_idx:
            # End past the last frame: audio to the end asked for, or to its own end if sooner.
            ds = a[0] - v[0]
            want = min(end_abs, src.audio_end()) - src.pts[exp_idx[0]]
            de = (a[1] - v[0]) - want
            checks["audio"] = (abs(ds) <= AUDIO_TOL and abs(de) <= AUDIO_TOL,
                               f"start {ds * 1000:+.0f}ms vs video, end {de * 1000:+.0f}ms vs expected "
                               f"({want:.3f}s)")
        else:
            ds, de = a[0] - v[0], a[1] - v[1]
            checks["audio"] = (abs(ds) <= AUDIO_TOL and abs(de) <= AUDIO_TOL,
                               f"start {ds * 1000:+.0f}ms, end {de * 1000:+.0f}ms vs video")

    sizes, want_sizes = ffm.frame_sizes(out), src.frame_sizes()
    rot, want_rot = ffm.rotation(out), src.rotation()
    checks["picture"] = (sizes == want_sizes and rot == want_rot,
                         f"frame sizes {sizes} (source {want_sizes}), rotation {rot} (source {want_rot})")

    fmt, tags = ffm.format_info(out)
    want_tags = {k: v for k, v in src.format_tags().items() if k in ("title", "creation_time")}
    lost = {k: v for k, v in want_tags.items() if tags.get(k) != v}
    if want_tags:
        checks["metadata"] = (not lost, "kept " + ", ".join(want_tags) if not lost else f"lost/changed {lost}")
    if case.dovi is not None:
        warned = DOVI_WARNING in p.stderr
        checks["dovi"] = (warned == case.dovi, ("warned" if warned else "no warning") +
                          (" (expected)" if warned == case.dovi else " (unexpected)"))
    if case.out_ext:
        want_fmt = {".mkv": "matroska", ".mp4": "mp4", ".webm": "webm", ".ts": "mpegts"}[case.out_ext]
        checks["container"] = (want_fmt in fmt.split(","), f"{fmt} for {case.out_ext}")
    return case, checks, elapsed, out


def _check_timing(src, out, out_idx, log):
    issues = []
    opts = ffm.frame_pts(out)
    if len(opts) == len(out_idx):
        s0, o0 = src.pts[out_idx[0]], opts[0]
        worst = max(range(len(opts)), key=lambda k: abs((opts[k] - o0) - (src.pts[out_idx[k]] - s0)))
        dev = (opts[worst] - o0) - (src.pts[out_idx[worst]] - s0)
        if abs(dev) > TIMING_TOL:
            issues.append(f"output #{worst} off by {dev * 1000:+.1f}ms")
        li = out_idx[-1]
        last_dur = next((pk[3] for pk in src.packets if abs(pk[0] - src.pts[li]) < ffm.EPS), 0) or src.fdur
        want_end = src.pts[li] - s0 + last_dur
        v = ffm.stream_span(out, "v:0")
        if v and v[1] - v[0] < want_end - TIMING_TOL - src.fdur:
            issues.append(f"video lasts {v[1] - v[0]:.3f}s, frames span {want_end:.3f}s")
    else:
        issues.append(f"{len(opts)} frame times for {len(out_idx)} frames")
    n_dts = log.count("Non-monotonic DTS")
    if n_dts:
        issues.append(f"{n_dts} 'Non-monotonic DTS' in the log")
    return (not issues, "; ".join(issues) or "ok")


def status(case, checks):
    """PASS / FAIL / XFAIL (known limitation still there) / XPASS (known limitation gone)."""
    xf = case.src.xfail
    failed = [c for c, (good, _) in checks.items() if good is False]
    if any(c not in xf for c in failed):
        return "FAIL"
    if failed:
        return "XFAIL"
    # A known limitation only counts as lifted where it could show at all.
    applicable = [c for c in xf if c in checks and checks[c][0] and
                  (c != "reencode" or getattr(case, "reencode_applicable", False))]
    return "XPASS" if applicable else "PASS"
