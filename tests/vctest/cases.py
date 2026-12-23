"""Cut cases: run video-cut.sh on a source and verify the result frame by frame.

Cut points are placed relative to each source's actual keyframes, to hit every boundary situation:
on a keyframe, a few ms before or after one, in the "seek blind spot" between a keyframe's DTS and
PTS, mid-GOP, one frame around a keyframe, within one GOP, end past the end of the file, frame-number
syntax... Sources with too few keyframes for those (short external videos, a single frame) still get
the cases that don't depend on keyframes: whole file, first frame, last frame...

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
  audio     audio present (if the source has some in the cut), starting with the video (within 50ms:
            stream-copied audio starts on a packet boundary, e.g. 21ms for AAC) and ending with it, or
            with the source's audio if that ends sooner; for an end past the last video frame: at the
            end asked for, or at the source audio's own end if sooner. No audio when the source's audio
            ends before the cut starts
  sync      (generated sources) the audio is the right part of the source's: the test tone's pitch
            steps (one every 0.5s, each pitch distinct) fall where they did relative to the video
            (within 5ms), and none is missing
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

import bisect
import hashlib
import os
import shlex
import shutil
import threading
import time

from . import ffm

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "..", "video-cut.sh")

# Patch forcing the script's Dolby Vision detection on. Must match exactly one line of the script: if
# the detection is rewritten, the Dolby Vision cases fail (ERROR) until this is updated.
DOVI_PATCH = ("\nhas_dovi=0\n", "\nhas_dovi=1\n")
DOVI_WARNING = "Dolby Vision metadata dropped"


_dovi_lock = threading.Lock()


def dovi_script(out_dir):
    """Copy of video-cut.sh with Dolby Vision detection forced on (shared by the cases, run in parallel)."""
    with open(SCRIPT) as f:
        text = f.read()
    old, new = DOVI_PATCH
    if text.count(old) != 1:
        raise RuntimeError(f"can't force Dolby Vision detection: {old.strip()!r} is not exactly once in "
                           "video-cut.sh (update cases.DOVI_PATCH)")
    path, patched = os.path.join(out_dir, "video-cut.dovi.sh"), text.replace(old, new)
    # Written once, not per case: on a Windows drive (WSL), a file being replaced is briefly missing, and
    # a case running in parallel then fails to start it.
    with _dovi_lock:
        if os.path.exists(path):
            with open(path) as f:
                if f.read() == patched:
                    return path
        with open(path, "w") as f:
            f.write(patched)
    return path
AUDIO_TOL = 0.05
SYNC_TOL = 0.005  # stream-copied audio keeps its samples' times: what's left is the step detection's
TIMING_TOL = 0.0025  # 1ms time bases (mkv) round each side: 2ms seen, harmless next to a 16ms+ frame


class Case:
    def __init__(self, src, name, start_arg, end_arg, start_s, end_s):
        self.src, self.name = src, name
        self.start_arg, self.end_arg = start_arg, end_arg
        self.start_s, self.end_s = start_s, end_s  # positions in seconds (from start_time)
        self.expect_fail = False  # the script must refuse this range (exit != 0, no output)
        self.out_ext = None       # output extension, if not the source's
        self.dovi = None          # Dolby Vision case: whether the "dropped" warning is expected
        self.alias = None         # output = the input: "same" path, "symlink" or "hardlink" to it

    @property
    def id(self):
        return f"{self.src.name}:{self.name}"


def _f(t):
    return f"{max(t, 0):.6f}"


def make_cases(src):
    """Cut cases for a source, placed relative to its keyframes."""
    pts, fd, st0 = src.pts, src.fdur, src.st0
    pos = lambda t: t - st0
    big = src.duration + 100
    cases = []

    def add(name, s, e, sa=None, ea=None):
        cases.append(Case(src, name, sa or _f(s), ea or _f(e), max(s, 0), e))
        return cases[-1]

    kfs = src.keyframes()[1:]  # keyframes after the first
    src.reduced = len(kfs) < 6  # too few for the keyframe-relative cases
    if not src.reduced:
        _keyframe_cases(src, add, kfs, big)

    # Cases that don't depend on keyframes.
    add("whole-file", 0, big, sa="0", ea="99999")
    # Frame numbers count from the container's start (fN = N / fps): only when the video starts there.
    by_number = src.fps and (src.cfr or len(pts) == 1) and abs(pts[0] - st0) < ffm.EPS
    if by_number:
        num, den = src.fps
        add("first-frame-only", 0, den / num, sa="f0", ea="f1")
        n = len(pts)
        add("last-frame-by-number", (n - 1) * den / num, n * den / num, sa=f"f{n - 1}", ea=f"f{n}")
    add("last-frame-only", pos(pts[-1]), big, ea="99999")
    if len(pts) > 1:
        # The video can start after the container's start_time (mpegts/mkv: audio first): f0-f1 may
        # then hold no frame. Cut the actual first frame by time too; and check that an empty range fails.
        add("first-frame-by-time", pos(pts[0]), pos(pts[1]))
        if pts[0] - st0 > 2 * ffm.EPS:
            add("before-first-frame", 0, pos(pts[0]) - ffm.EPS).expect_fail = True
        # Ends at the last frame (excluded), from early on: most of the file must still be copied.
        early = pos(pts[len(pts) // 10])
        add("end-on-last-frame", early, pos(pts[-1]))
        if pos(pts[-2]) > early + ffm.EPS:  # (not with two frames: an empty range)
            add("end-on-penultimate-frame", early, pos(pts[-2]))
        add("end-just-after-last-frame", early, pos(pts[-1]) + ffm.EPS / 2)  # within eps: still excluded

    # A cut too short for any audio packet to start in it (1 frame at 60fps vs 21ms AAC packets): no audio.
    # (Binary searches: with --source, these lists hold hundreds of thousands of entries.)
    starts = sorted(p for p, _ in src.apkts)
    for i in range(3, len(pts) - 1) if starts else ():
        k = bisect.bisect_left(starts, pts[i] - ffm.EPS)
        if k == len(starts) or starts[k] >= pts[i + 1]:
            add("shorter-than-an-audio-packet", pos(pts[i]), pos(pts[i + 1]))
            break
    # An audio packet starting just before a frame, within eps: it counts as starting with the frame,
    # and the copy must really start on it (else the next one plays a packet early: checked by "sync").
    for i, t in enumerate(pts):
        k = bisect.bisect_left(starts, t - ffm.EPS + 2e-6)
        if t - st0 > 1 and k < len(starts) and starts[k] < t - 2e-6:
            add("audio-packet-just-before-start", pos(t), pos(t) + 3)
            break
    # An end where an audio packet starts too (within eps): that packet is left out. From 0 (no seek)
    # and from later on (seek).
    for name, i in (("end-on-audio-packet-from-0", 0), ("end-on-audio-packet", 17)):
        for t in pts[i + 20:]:
            k = bisect.bisect_left(starts, t - ffm.EPS + 2e-6)
            if k < len(starts) and starts[k] <= t:
                add(name, pos(pts[i]), pos(t))
                break
    # The first audio packet after the start is one ffprobe prints with an extra CSV field (side data,
    # MPEG-TS): the script must still parse its time to delay the audio (checked by "sync").
    pk = src.apkts
    for j in range(1, len(pk)):
        p, extra = pk[j]
        if not extra or p - st0 <= 1:
            continue
        i = bisect.bisect_left(pts, p - 2 * ffm.EPS) - 1  # last frame clearly before the packet
        if i >= 0 and pk[j - 1][0] < pts[i] - ffm.EPS:
            add("audio-packet-with-side-data", pos(pts[i]), pos(pts[i]) + 3)
            break
    # Audio ending before the video: a cut across the audio's end, and one entirely after it.
    a_end = src.audio_end() if src.has_audio else None
    if a_end is not None and pts[-1] - a_end > 4:
        add("across-audio-end", pos(a_end) - 2, pos(a_end) + 2)
        add("after-audio-end", pos(a_end) + 1, pos(a_end) + 3)

    # Arguments the script must refuse (on one source: they don't depend on it).
    if src.generated and src.name == "hevc_open.mp4":
        add("invalid-time", 0, 1, sa="1:xx").expect_fail = True
        add("inverted-range", 3, 2).expect_fail = True
        add("output-is-a-directory", 1, 2).expect_fail = True  # (run_case makes the directory)
        c = add("existing-output-kept-on-failure", 1, 2)
        c.expect_fail, c.alias = True, "failed-write"
        for alias in ("same", "symlink", "hardlink"):
            c = add(f"output-is-input-{alias}", 1, 2)
            c.expect_fail, c.alias = True, alias
    return cases


def _keyframe_cases(src, add, kfs, big):
    pts, fd, st0 = src.pts, src.fdur, src.st0
    pos = lambda t: t - st0
    a, b = kfs[1], kfs[len(kfs) // 2 + 1]
    last_kf = kfs[-1]
    idx = {round(t, 6): i for i, t in enumerate(pts)}
    ia, ib = idx.get(round(a[0], 6)), idx.get(round(b[0], 6))
    # A few ms off a keyframe: less than half a frame, but well above timestamp rounding (1ms in mkv).
    q = max(4 * ffm.EPS, min(fd / 4, 0.005))

    add("start-0", 0, pos(b[0]) + 2.5 * fd, sa="0")
    add("on-keyframes", pos(a[0]), pos(b[0]))
    blind = [t for t in pts if a[1] + ffm.EPS < t < a[0] - ffm.EPS]
    if blind:  # B-frame sources: start on the frame just before a keyframe whose DTS precedes it (the
        # part of the blind spot where a plain mp4 seek loses frames; see the mp4-seeks-by-dts probe)
        add("seek-blind-spot", pos(blind[-1]), pos(b[0]) + 3.5 * fd)
    add("mid-gop", pos(a[0]) + 2.5 * fd, pos(b[0]) + 3.5 * fd)
    if ia and ib and ib + 1 < len(pts):
        add("frame-around-keyframes", pos(pts[ia - 1]), pos(pts[ib + 1]))
    # Ends and starts a few ms around keyframes: the frame at the keyframe is in or out by those ms.
    add("end-just-after-keyframe", pos(a[0]), pos(b[0]) + q)
    add("end-just-before-keyframe", pos(a[0]), pos(b[0]) - q)
    add("start-just-after-keyframe", pos(a[0]) + q, pos(b[0]))
    add("start-just-before-keyframe", pos(a[0]) - q, pos(b[0]))
    add("within-one-gop", pos(a[0]) + 1.5 * fd, pos(a[0]) + 7.5 * fd)
    add("around-one-keyframe", pos(a[0]) - 3.5 * fd, pos(a[0]) + 3.5 * fd)
    add("end-past-eof", pos(b[0]) + 1.5 * fd, big, ea="99999")
    add("last-gop-to-eof", pos(last_kf[0]) + 1.5 * fd, big, ea="99999")
    if src.cfr and src.fps and ia and ib:
        num, den = src.fps
        c = add("frame-numbers", 0, 0, sa=f"f{ia + 2}", ea=f"f{ib + 3}")
        c.start_s, c.end_s = (ia + 2) * den / num, (ib + 3) * den / num
    # Dolby Vision path (HEVC only), with the patched script: stubs re-encoded → stripped + warning;
    # a range re-encoded whole → same; a copy without stubs → kept, no warning.
    if src.codec == "hevc" and src.generated and not src.name.startswith("long_"):
        for name, s_, e_, warn in [("dovi-stubs", pos(a[0]) + 2.5 * fd, pos(b[0]) + 3.5 * fd, True),
                                   ("dovi-reencode-whole", pos(a[0]) + 1.5 * fd, pos(a[0]) + 7.5 * fd, True),
                                   ("dovi-copy-only", 0, big, False)]:
            add(name, s_, e_, ea="99999" if e_ == big else None, sa="0" if s_ == 0 else None).dovi = warn
    # An output in another container than the input's (the script's parts stay in the input's).
    add("other-container", pos(a[0]) + 2.5 * fd, pos(b[0]) + 3.5 * fd).out_ext = (
        ".mp4" if src.path.endswith(".mkv") else ".mkv")
    # Audio longer than the video: an end between the two ends keeps the audio up to that end.
    a_end = src.audio_end() if src.has_audio else None
    if a_end is not None and a_end - pts[-1] > 1:
        add("end-in-audio-overhang", pos(b[0]) + 1.5 * fd, pos((pts[-1] + a_end) / 2))


def ideal_k1(src, start_abs):
    """First keyframe displayed at/after start (None if none)."""
    return next((p[0] for p in src.packets if p[2] and p[0] >= start_abs - ffm.EPS), None)


def reencode_bound(src, start_abs, end_abs, k1=None):
    """Frames that must be re-encoded at most, mirroring the strategy: head [start, K1) + tail [T, end),
    with K1/K2 the first/last keyframe in the range (any keyframe: what an ideal cutter could use),
    T the earliest display time among packets decoded from K2 on. Everything if no copyable span.
    k1: the keyframe to copy from, if not the first one in the range."""
    pk, e = src.packets, ffm.EPS
    half = src.fdur / 2
    in_range = [t for t in src.pts if start_abs - e <= t < end_abs - e]
    k1 = ideal_k1(src, start_abs) if k1 is None else k1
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
    """Map output frames to source frame indices (presentation order). Also returns how many frames were
    ambiguous: another source frame matched as well as the expected one, which was then assumed."""
    diff = lambda x, y: sum(abs(p - q) for p, q in zip(x, y))
    res, guess, ambiguous = [], exp_idx[0] if exp_idx else 0, 0
    for k, oid in enumerate(out_ids):
        lo, hi = max(0, guess - 30), min(len(src.ids), guess + 31)
        if src.generated:
            cands = [i for i in range(lo, hi) if src.ids[i] == oid]
            best = min(cands, key=lambda i: abs(i - guess)) if cands else None
        else:
            dist = {i: diff(oid, src.ids[i]) for i in range(lo, hi)}
            best = min(dist, key=dist.get)
            # Real videos hold runs of (nearly) identical frames (title cards, fades), where the closest
            # one can be a neighbour of the right one. If the two are that close in the source (under 1 grey
            # level on average), take the expected frame unless the output is clearly nearer to the other:
            # by over half of what separates the two (an exact copy of the other is nearer by all of it, so
            # a duplicate shows however small the motion).
            if best != guess and guess in dist:
                apart = diff(src.ids[best], src.ids[guess])
                if apart <= len(oid) and dist[guess] - dist[best] <= apart / 2:
                    best = guess
                    ambiguous += 1
        res.append(best)
        guess = (best if best is not None else guess) + 1
    return res, ambiguous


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


def _md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _run_failed_write(case, out_dir, timeout):
    """The final write fails half-way: an existing output must be left byte-identical, and the temp
    directory removed. An ffmpeg wrapper, first in PATH, runs the real ffmpeg except for the final mux
    (the only command with -map_metadata), where it writes some bytes to the file it was given, then
    fails; it leaves a marker, to prove that this point was reached. In a directory of its own: other
    cases running in parallel have temp directories in out_dir."""
    d = os.path.join(out_dir, f"{case.src.name}.{case.name}")
    os.makedirs(d, exist_ok=True)
    out = os.path.join(d, "out" + os.path.splitext(case.src.path)[1])
    bin_dir, marker = os.path.join(d, "bin"), os.path.join(d, "final-mux-reached")
    os.makedirs(bin_dir, exist_ok=True)
    wrapper = os.path.join(bin_dir, "ffmpeg")
    with open(wrapper, "w") as f:
        f.write(f"""#!/bin/bash
case " $* " in
    *" -map_metadata "*) echo partial > "${{@: -1}}"; touch {shlex.quote(marker)}; exit 1 ;;
esac
exec {shlex.quote(shutil.which("ffmpeg"))} "$@"
""")
    os.chmod(wrapper, 0o755)
    content = b"existing output, must survive a failed cut\n"
    with open(out, "wb") as f:
        f.write(content)
    t0 = time.time()
    p = ffm.run(["env", f"PATH={bin_dir}{os.pathsep}{os.environ['PATH']}", "bash", SCRIPT,
                 case.start_arg, case.end_arg, case.src.path, out], timeout=timeout)
    el = time.time() - t0
    reached = os.path.exists(marker)
    with open(out, "rb") as f:
        kept = f.read() == content
    left = [n for n in os.listdir(d) if n.startswith(".video-cut.")]
    good = p.returncode != 0 and reached and kept and not left
    detail = (f"exit {p.returncode}, final mux {'reached' if reached else 'NOT REACHED'}, existing output {'kept' if kept else 'CHANGED'}"
              + (f", temp left behind: {left}" if left else ", temp removed"))
    return case, {"exit": (good, detail)}, el, out


def _run_alias(case, out_dir, timeout):
    """Output given as the input itself (or a link to it): must be refused, the input untouched. Run on
    a copy of the source, in the cache (the same filesystem as real use: /mnt/c under WSL)."""
    if case.alias == "failed-write":
        return _run_failed_write(case, out_dir, timeout)
    src = case.src
    ext = os.path.splitext(src.path)[1]
    inp = os.path.join(out_dir, f"{src.name}.{case.name}.input{ext}")
    shutil.copyfile(src.path, inp)
    out = inp
    if case.alias != "same":
        out = os.path.join(out_dir, f"{src.name}.{case.name}{ext}")
        if os.path.lexists(out):
            os.remove(out)
        (os.symlink if case.alias == "symlink" else os.link)(os.path.basename(inp) if case.alias == "symlink" else inp, out)
    before = _md5(inp)
    t0 = time.time()
    p = ffm.run(["bash", SCRIPT, case.start_arg, case.end_arg, inp, out], timeout=timeout)
    el = time.time() - t0
    intact = _md5(inp) == before
    good = p.returncode != 0 and intact
    detail = ("refused: " + "".join(p.stderr.strip().splitlines()[-1:]) if good else
              f"exit {p.returncode}, input {'intact' if intact else 'MODIFIED'}")
    return case, {"exit": (good, detail)}, el, out


def run_case(case, out_dir, timeout=900):
    src = case.src
    if case.alias:
        return _run_alias(case, out_dir, timeout)
    ext = case.out_ext or os.path.splitext(src.path)[1]
    out = os.path.join(out_dir, f"{src.name}.{case.name}{ext}".replace(os.sep, "_"))
    log = out + ".log"
    t0 = time.time()
    script = dovi_script(out_dir) if case.dovi is not None else SCRIPT
    if case.name == "output-is-a-directory":
        out = os.path.join(out_dir, f"{src.name}.{case.name}.d{ext}")
        os.makedirs(out, exist_ok=True)
        p = ffm.run(["bash", script, case.start_arg, case.end_arg, src.path, out], timeout=timeout)
        good = p.returncode != 0 and not os.listdir(out)
        return case, {"exit": (good, "refused, nothing written in it" if good else
                               f"exit {p.returncode}, wrote {os.listdir(out)}")}, time.time() - t0, out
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
    out_idx, ambiguous = _trace(src, out_ids, exp_idx)
    frames_ok = out_idx == exp_idx
    checks["frames"] = (frames_ok, f"{len(out_idx)} frames" + (f", {ambiguous} visually ambiguous" if ambiguous else "")
                        if frames_ok else _describe_mismatch(out_idx, exp_idx))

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
        # Where only some keyframes are non-IDR, the limitation excuses just the cuts whose K1 is one, and
        # only up to the next IDR keyframe: re-encoding more than that is a failure.
        if src.non_idr is not None:
            bad = {src.pts[n] for n in src.non_idr}
            idr = next((p[0] for p in src.packets if p[2] and p[0] >= start_abs - ffm.EPS
                        and not any(abs(p[0] - t) <= ffm.EPS for t in bad)), None)
            case.reencode_applicable &= idr != k1
            limit = reencode_bound(src, start_abs, end_abs, idr)[0] if idr is not None else total
            case.reencode_over_limit = n_re > limit
            if n_re > limit > bound:
                checks["reencode"] = (False, f"{n_re} re-encoded, over the known limitation's {limit} (of {total})")
    else:
        checks["reencode"] = (None, "skipped (frames differ)")

    if src.has_audio and exp_idx:
        v, a = ffm.stream_span(out, "v:0"), ffm.stream_span(out, "a:0")
        first, a_end = src.pts[exp_idx[0]], src.audio_end()
        # The audio is copied whole packets at a time, from the first one starting at/after the first
        # frame: none if no packet starts within the cut (audio ended, or a cut shorter than a packet).
        eof = end_abs > src.pts[-1] + ffm.EPS
        stop_abs = end_abs if eof else min(t for t in src.pts if t >= end_abs - ffm.EPS)
        # Exactly those packets, which the ±50ms on the audio's end can't tell (a packet lasts ~20ms). From
        # the very start of the file, the encoder's priming packets (before the first frame) come too.
        starts = [p for p, _ in src.apkts if p < stop_abs - ffm.EPS]
        copied = [p for p in starts if p >= first - ffm.EPS]
        none_expected = not copied
        if copied and copied[0] - ffm.EPS <= src.st0:
            copied = starts
        if a is None or none_expected:
            checks["audio"] = (a is None and none_expected,
                               "none (no audio packet starts within the cut)" if a is None and none_expected
                               else "no audio stream" if a is None else
                               "present, though no source audio packet starts within the cut")
        else:
            # Audio to the video's end, or for an end past the last frame to the end asked for; either
            # way to the source audio's own end if sooner.
            stop = end_abs - first if end_abs > src.pts[-1] + ffm.EPS else v[1] - v[0]
            want = min(stop, a_end - first)
            ds, de = a[0] - v[0], (a[1] - v[0]) - want
            n = len(ffm.audio_packets(out))
            checks["audio"] = (abs(ds) <= AUDIO_TOL and abs(de) <= AUDIO_TOL and n == len(copied),
                               f"start {ds * 1000:+.0f}ms vs video, end {de * 1000:+.0f}ms vs expected "
                               f"({want:.3f}s), {n} packets" +
                               (f", expected {len(copied)}" if n != len(copied) else ""))
            if frames_ok and getattr(src, "tone", None):
                sync = _check_sync(src, out, first, ffm.frame_pts(out)[0], a)  # (None, why): not measurable
                if sync:
                    checks["sync"] = sync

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


def _check_sync(src, out, first, v0, a_span):
    """The output audio's tone steps must sit where they did relative to the video: a step at output
    time t maps to source time t - v0 + first (v0: the output's first frame, first: the same frame in
    the source). Also, no step inside the output's audio span may be missing."""
    ks = [k for _, k in src.tone]
    if len(set(ks)) != len(ks):  # the tone repeats (long sources: copies joined): steps ambiguous
        return None
    src_steps = {k: t for t, k in src.tone[1:]}  # [1:]: the first run's start is the audio's start
    out_steps = ffm.tone_steps(out)[1:]
    devs, unknown = [], []
    for t, k in out_steps:
        if k in src_steps:
            devs.append((t - v0 + first) - src_steps[k])
        else:
            unknown.append(k)
    lo, hi = a_span[0] - v0 + first, a_span[1] - v0 + first
    seen = {k for _, k in out_steps}
    missing = [k for k, t in src_steps.items() if lo + 0.03 < t < hi - 0.03 and k not in seen]
    if not devs and not missing and not unknown:
        return None, "not measurable: no tone step within the cut (one every 0.5s)"
    worst = max(devs, key=abs) if devs else 0.0
    good = not unknown and not missing and abs(worst) <= SYNC_TOL
    detail = f"{len(devs)} tone steps, worst {worst * 1000:+.1f}ms"
    if missing:
        detail += f", {len(missing)} missing (from {min(src_steps[k] for k in missing) - first:.2f}s)"
    if unknown:
        detail += f", {len(unknown)} not in the source"
    return good, detail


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
    if any(c not in xf or (c == "reencode" and getattr(case, "reencode_over_limit", False)) for c in failed):
        return "FAIL"
    if failed:
        return "XFAIL"
    # A known limitation only counts as lifted where it could show at all.
    applicable = [c for c in xf if c in checks and checks[c][0] and
                  (c != "reencode" or getattr(case, "reencode_applicable", False))]
    return "XPASS" if applicable else "PASS"
