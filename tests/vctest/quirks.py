"""ffmpeg quirk probes and canaries.

Quirk probes reproduce, in isolation, each ffmpeg behaviour video-cut.sh works around:
  PRESENT  the quirk is still there: the workaround is still needed
  GONE     the quirk no longer reproduces: the workaround may be removable/simplifiable
           (re-run the cut cases after simplifying: they are the real safety net)
  N/A      the probe couldn't run (missing encoder, source lacks the needed structure...)

Canaries check ffmpeg output formats the script parses: OK, or BROKEN (the script needs updating).
One checks the suite itself: how it recognizes frames on real videos (--source).
"""

import os
import re

from . import cases, ffm


class Probe:
    def __init__(self, name, what, workaround, fn, needs, kind="quirk"):
        self.name, self.what, self.workaround, self.fn, self.needs, self.kind = name, what, workaround, fn, needs, kind


PROBES = []


def probe(name, what, workaround, needs=(), kind="quirk"):
    def deco(fn):
        PROBES.append(Probe(name, what, workaround, fn, list(needs), kind))
        return fn
    return deco


def _first_code(path, args_before=(), args_after=()):
    codes = _codes(path, args_before, args_after, frames=1)
    return codes[0] if codes else None


def _codes(path, args_before=(), args_after=(), frames=None):
    vf = f"crop={ffm.WIDTH}:{ffm.BAND_H}:0:0,scale={ffm.CODE_BITS}:1:flags=area,format=gray"
    cmd = ["ffmpeg", "-v", "error", *args_before, "-i", path, "-map", "0:v:0", *args_after]
    if frames:
        cmd += ["-frames:v", str(frames)]
    cmd += ["-fps_mode", "passthrough", "-vf", vf, "-f", "rawvideo", "-"]
    p = ffm.run(cmd, text=False)
    raw = p.stdout
    n = ffm.CODE_BITS
    return [sum(1 << i for i, b in enumerate(raw[j:j + n]) if b > 128) for j in range(0, len(raw) - n + 1, n)]


def _second_keyframe_with_leading(src):
    """A keyframe (not the first) followed in decode order by frames displayed before it."""
    pk = src.packets
    for i, p in enumerate(pk):
        if p[2] and i > 0 and any(q[0] < p[0] - ffm.EPS for q in pk[i + 1:i + 17]) and p[0] > 1:
            return p
    return None


def _t_after(src, kf_pts):
    """T for keyframe kf: earliest display time among packets decoded from it on."""
    pk = src.packets
    i = next(i for i, p in enumerate(pk) if p[2] and abs(p[0] - kf_pts) < ffm.EPS)
    return min(p[0] for p in pk[i:i + 65])


# ---------------------------------------------------------------------------------------------------

@probe("frame-pkt_dts-lags-pts",
       "decoded frames' pkt_dts_time lags the frame's real PTS by the decoder delay (B-frames)",
       "keyframes are located from demuxed packets (probe_packets: K flag + PTS), not decoded frames",
       needs=["hevc_open.mp4"])
def _(ctx):
    src = ctx.src("hevc_open.mp4")
    out = ffm.ok(["ffprobe", "-v", "error", "-read_intervals", "0%10", "-select_streams", "v:0", "-show_frames",
                  "-skip_frame", "nokey", "-show_entries", "frame=pts_time,pkt_dts_time", "-of", "csv=p=0",
                  src.path]).stdout
    kdts = {round(p[0], 4): p[1] for p in src.packets if p[2]}
    worst = 0.0
    for line in out.split():
        f = line.split(",")
        if len(f) >= 2 and "N/A" not in f[:2]:
            pts, pdts = float(f[0]), float(f[1])
            if round(pts, 4) in kdts:
                worst = max(worst, abs(pdts - kdts[round(pts, 4)]))
    return worst > src.fdur / 2, f"largest keyframe pkt_dts_time error: {worst:.3f}s"


@probe("mp4-seeks-by-dts",
       "input -ss X lands on a keyframe whose DTS <= X but PTS > X; frames displayed in between are lost",
       "seeks target the DTS of a keyframe displayed at/before the wanted time, then trim by PTS "
       "(reencode(), middle copy)",
       needs=["hevc_open.mp4"])
def _(ctx):
    src = ctx.src("hevc_open.mp4")
    # The demuxer compares the DTS *before* the edit-list shift (the stream's B-frame reorder delay),
    # so only part of each blind spot loses frames: try every frame in the blind spots of 5 keyframes.
    tried, wrong, example = 0, 0, ""
    for k in src.keyframes()[1:6]:
        for i, t in enumerate(src.pts):
            if k[1] + ffm.EPS < t < k[0] - ffm.EPS:
                tried += 1
                got = _first_code(src.path, ["-ss", f"{t - src.st0:.6f}"])
                if got != src.ids[i]:
                    wrong += 1
                    example = example or f", e.g. -ss {t - src.st0:.6f} → frame #{got}, expected #{src.ids[i]}"
    if not tried:
        return None, "no frame displayed between a keyframe's DTS and PTS"
    return wrong > 0, f"{wrong} of {tried} seek targets in blind spots start on the wrong frame{example}"


@probe("copy-output-seek-uses-dts",
       "stream copy with output -ss compares DTS: a keyframe exactly at the seek point is dropped "
       "(even -ss 0 loses the first GOP)",
       "middle part selected by PTS with the noise bitstream filter instead of output -ss/-to; "
       "audio: no output -ss at start 0",
       needs=["hevc_open.mp4"])
def _(ctx):
    src = ctx.src("hevc_open.mp4")
    out = ctx.tmp("copy_ss0.mp4")
    ffm.ok(["ffmpeg", "-v", "error", "-y", "-i", src.path, "-map", "0:v:0", "-ss", "0", "-t", "3", "-c", "copy", out])
    got = _first_code(out)
    return got != src.ids[0], f"'-ss 0 -c copy': first frame #{got}, expected #{src.ids[0]}"


@probe("concat-keeps-first-header-only",
       "the concat demuxer keeps only the first part's codec header (parameter sets): parts made by "
       "another encoder decode with the wrong SPS",
       "when joining: *_mp4toannexb on the copy + dump_extra on the stubs (in-band parameter sets), "
       "hev1/avc3 tag in mp4",
       needs=["hevc_open.mp4"])
def _(ctx):
    src = ctx.src("hevc_open.mp4")
    k = src.keyframes()[2]
    t = _t_after(src, src.keyframes()[4][0])
    stub, mid, lst, joined = ctx.tmp("j_stub.mp4"), ctx.tmp("j_mid.mp4"), ctx.tmp("j.txt"), ctx.tmp("j.mp4")
    ffm.ok(["ffmpeg", "-v", "error", "-y", "-i", src.path, "-map", "0:v:0", "-vf", f"trim=end={k[0] - ffm.EPS}",
            "-c:v", "libx265", "-x265-params", "log-level=error", "-video_track_timescale", "19200", stub])
    ffm.ok(["ffmpeg", "-v", "error", "-y", "-ss", f"{k[1] + ffm.EPS}", "-copyts", "-i", src.path, "-map", "0:v:0",
            "-c", "copy", "-bsf:v", f"noise=drop=lt(pts*tb\\,{k[0] - src.fdur / 2})+gte(pts*tb\\,{t - src.fdur / 2}),"
            "setts=pts=PTS-STARTPTS:dts=DTS-STARTPTS", mid])
    with open(lst, "w") as f:
        f.write(f"file '{os.path.basename(stub)}'\nfile '{os.path.basename(mid)}'\n")
    ffm.ok(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", joined])
    errs = ffm.decode_errors(joined)
    return bool(errs), f"plain concat of x265 stub + copied part: {len(errs)} decode errors"


@probe("annexb-filter-noop-on-encoder-output",
       "hevc_mp4toannexb adds no in-band parameter sets to an encoder's output (already Annex B)",
       "stubs repeat their headers with dump_extra=freq=keyframe",
       needs=["hevc_open.mp4"])
def _(ctx):
    src = ctx.src("hevc_open.mp4")
    out = ctx.tmp("annexb.mp4")
    ffm.ok(["ffmpeg", "-v", "error", "-y", "-i", src.path, "-map", "0:v:0", "-frames:v", "3", "-c:v", "libx265",
            "-x265-params", "log-level=error", "-bsf:v", "hevc_mp4toannexb", "-tag:v", "hev1", out])
    nals = _first_packet_nals(out)
    has_ps = {32, 33, 34} <= set(nals)
    return not has_ps, f"first packet NAL types: {nals}"


def _first_packet_nals(path):
    p = ffm.run(["ffmpeg", "-v", "info", "-nostats", "-i", path, "-map", "0:v:0", "-c", "copy",
                 "-bsf:v", "trace_headers", "-frames:v", "1", "-f", "null", "-"])
    nals, seen = [], False
    for line in p.stderr.splitlines():
        if "Packet:" in line:
            if seen:
                break
            seen = True
        elif seen and "nal_unit_type" in line:
            nals.append(int(line.split("=")[-1]))
    return nals


@probe("h264-join-at-non-idr-breaks",
       "joining H.264 at a non-IDR (open-GOP recovery point) keyframe after foreign frames breaks "
       "the decoder's picture order (frames output out of order / duplicated)",
       "is_splice_point(): H.264 is only joined at IDR frames (else the range is re-encoded)",
       needs=["h264_open.mp4"])
def _(ctx):
    src = ctx.src("h264_open.mp4")
    kfs = src.keyframes()
    if len(kfs) < 5:
        return None, "not enough keyframes"
    k = kfs[2]
    if 5 in _packet_nals_at(src, k):
        return None, "keyframe is an IDR (source isn't open-GOP)"
    t = _t_after(src, kfs[4][0])
    stub, mid, lst, joined = ctx.tmp("h_stub.mp4"), ctx.tmp("h_mid.mp4"), ctx.tmp("h.txt"), ctx.tmp("h.mp4")
    ffm.ok(["ffmpeg", "-v", "error", "-y", "-i", src.path, "-map", "0:v:0", "-vf", f"trim=end={k[0] - ffm.EPS}",
            "-c:v", "libx264", "-bsf:v", "dump_extra=freq=keyframe", "-tag:v", "avc3", stub])
    ffm.ok(["ffmpeg", "-v", "error", "-y", "-ss", f"{k[1] + ffm.EPS}", "-copyts", "-i", src.path, "-map", "0:v:0",
            "-c", "copy", "-bsf:v", f"noise=drop=lt(pts*tb\\,{k[0] - src.fdur / 2})+gte(pts*tb\\,{t - src.fdur / 2}),"
            "setts=pts=PTS-STARTPTS:dts=DTS-STARTPTS,h264_mp4toannexb", "-tag:v", "avc3", mid])
    with open(lst, "w") as f:
        f.write(f"file '{os.path.basename(stub)}'\nfile '{os.path.basename(mid)}'\n")
    ffm.ok(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", "-tag:v", "avc3", joined])
    got = _codes(joined)
    exp = [c for c, p in zip(src.ids, src.pts) if p < t - ffm.EPS]
    return got != exp, f"{len(got)} frames, {'in order' if got == exp else 'NOT the expected sequence'} " \
                       f"(expected {len(exp)})"


def _packet_nals_at(src, k):
    p = ffm.run(["ffmpeg", "-v", "info", "-nostats", "-ss", f"{k[1] + ffm.EPS - src.st0}", "-to",
                 f"{k[0] + 1 - src.st0}", "-copyts", "-i", src.path, "-map", "0:v:0", "-c", "copy",
                 "-bsf:v", "trace_headers", "-f", "null", "-"])
    tbn, _, tbd = ffm.probe_value(src.path, "stream=time_base", "v:0").partition("/")
    nals, cur = [], False
    for line in p.stderr.splitlines():
        if "Packet:" in line:
            if cur:
                break
            m = re.search(r"pts (-?\d+)", line)
            cur = bool(m) and abs(int(m.group(1)) * int(tbn) / int(tbd) - k[0]) < ffm.EPS
        elif cur and "nal_unit_type" in line:
            nals.append(int(line.split("=")[-1]))
    return nals


@probe("copy-keeps-leading-frames",
       "stream copy from an open-GOP keyframe keeps its leading (RASL) frames, displayed before it and "
       "undecodable without the previous GOP (they overlap the head stub at the join)",
       "the middle copy drops packets displayed before K1 (noise bsf lower bound)",
       needs=["hevc_open.mp4"])
def _(ctx):
    src = ctx.src("hevc_open.mp4")
    k = _second_keyframe_with_leading(src)
    if not k:
        return None, "source has no open-GOP keyframe"
    out = ctx.tmp("lead.mp4")
    ffm.ok(["ffmpeg", "-v", "error", "-y", "-ss", f"{k[1] + ffm.EPS}", "-to", f"{k[0] + 1}", "-copyts",
            "-i", src.path, "-map", "0:v:0", "-c", "copy", out])
    # Leading frames: decoded after the keyframe, displayed before it (the demuxer may also have landed
    # on an earlier keyframe: packets decoded before this one don't count).
    pk = ffm.packets(out)
    ki = next((i for i, p in enumerate(pk) if p[2] and abs(p[0] - k[0]) < ffm.EPS), None)
    if ki is None:
        return None, "keyframe not found in the copy"
    early = [p for p in pk[ki + 1:] if p[0] < k[0] - ffm.EPS]
    return bool(early), f"{len(early)} leading packets kept after the keyframe"


@probe("mpegts-duplicate-stream-entries",
       "for MPEG-TS, ffprobe -show_entries stream=... lists each stream twice (program + streams)",
       "probe_stream() keeps the first line (head -n1)",
       needs=["hevc_open.ts"])
def _(ctx):
    src = ctx.src("hevc_open.ts")
    out = ffm.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name",
                   "-of", "default=nw=1:nk=1", src.path]).stdout.split()
    return len(out) > 1, f"{len(out)} values: {out}"


@probe("audio-copy-ss0-drops-priming",
       "stream copy with output -ss 0 drops the AAC encoder-priming packets (negative timestamps)",
       "audio cut: no output -ss when starting at 0",
       needs=["hevc_open.mp4"])
def _(ctx):
    src = ctx.src("hevc_open.mp4")
    a, b = ctx.tmp("a_ss0.mp4"), ctx.tmp("a_none.mp4")
    ffm.ok(["ffmpeg", "-v", "error", "-y", "-i", src.path, "-map", "0:a:0", "-ss", "0", "-t", "1", "-c", "copy", a])
    ffm.ok(["ffmpeg", "-v", "error", "-y", "-i", src.path, "-map", "0:a:0", "-t", "1", "-c", "copy", b])
    na, nb = len(ffm.packets(a, "a:0")), len(ffm.packets(b, "a:0"))
    return na < nb, f"{na} packets with -ss 0, {nb} without"


@probe("matroska-missing-dts",
       "Matroska packets can lack a DTS (N/A)",
       "probe_packets() uses the PTS when the DTS is N/A",
       needs=["hevc_open.mkv"])
def _(ctx):
    src = ctx.src("hevc_open.mkv")
    out = ffm.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_packets", "-show_entries",
                   "packet=dts_time", "-of", "csv=p=0", src.path]).stdout.split()
    n = sum(1 for l in out if l.startswith("N/A"))
    return n > 0, f"{n} packets without DTS"


@probe("empty-part-breaks-concat",
       "a part with no frames (e.g. a head stub over a range before the first frame) makes the concat fail",
       "stubs are only made when frames are displayed in their range (AWK_COUNT_IN)",
       needs=["hevc_open.mkv"])
def _(ctx):
    src = ctx.src("hevc_open.mkv")
    empty, lst, joined = ctx.tmp("e_empty.mkv"), ctx.tmp("e.txt"), ctx.tmp("e.mkv")
    ffm.run(["ffmpeg", "-v", "error", "-y", "-i", src.path, "-map", "0:v:0", "-vf", "trim=start=1000",
             "-c:v", "libx265", "-x265-params", "log-level=error", empty])
    with open(lst, "w") as f:
        f.write(f"file '{os.path.basename(empty)}'\nfile '{os.path.abspath(src.path)}'\n")
    p = ffm.run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst, "-map", "0:v:0",
                 "-c", "copy", joined])
    return p.returncode != 0, "concat failed" if p.returncode else "concat succeeded"


@probe("concat-misscales-mixed-timebases",
       "the concat demuxer offsets a later part wrongly when its time base differs from the first part's "
       "(e.g. 1/1000 then 1/16000: the second part lands 16x too late)",
       "the copied part gets the same -video_track_timescale as the stubs (mid_mux_opts)",
       needs=["hevc_open.mkv"])
def _(ctx):
    src = ctx.src("hevc_open.mkv")
    a, b = ctx.tmp("tb_a.mp4"), ctx.tmp("tb_b.mp4")
    lst, joined = ctx.tmp("tb.txt"), ctx.tmp("tb.mp4")
    for out, ts in ((a, "1000"), (b, "16000")):
        ffm.run(["ffmpeg", "-v", "error", "-y", "-i", src.path, "-map", "0:v:0", "-t", "1",
                 "-c:v", "libx265", "-x265-params", "log-level=error:bframes=0",
                 "-video_track_timescale", ts, out])
    with open(lst, "w") as f:
        f.write(f"file '{os.path.basename(a)}'\nfile '{os.path.basename(b)}'\n")
    ffm.run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", joined])
    pts = sorted(p[0] for p in ffm.packets(joined))
    gaps = [y - x for x, y in zip(pts, pts[1:])]
    worst = max(gaps, default=0)
    return worst > 0.5, f"largest gap between frames of the joined file: {worst:.3f}s"


@probe("time-without-leading-zero-rejected",
       "ffmpeg rejects times like '.5' (as printed by bc for values < 1)",
       "fix_leading_zero() on every bc result",
       needs=["hevc_open.mp4"])
def _(ctx):
    src = ctx.src("hevc_open.mp4")
    p = ffm.run(["ffmpeg", "-v", "error", "-ss", ".5", "-i", src.path, "-frames:v", "1", "-f", "null", "-"])
    return p.returncode != 0, "rejected" if p.returncode else "accepted"


# ---- Canaries: output formats the script parses ----------------------------------------------------

@probe("trace_headers-format",
       "is_splice_point() parses trace_headers: a 'Packet: ... pts N' line, then that packet's "
       "'nal_unit_type ... = N' lines",
       "if BROKEN: H.264 IDR detection fails → every H.264 cut is re-encoded whole (slow, still correct)",
       needs=["h264_closed.mp4"], kind="canary")
def _(ctx):
    src = ctx.src("h264_closed.mp4")
    nals = _packet_nals_at(src, src.keyframes()[1])
    return 5 in nals, f"NAL types of an IDR keyframe packet: {nals}"


@probe("ffprobe-packet-csv",
       "probe_packets() parses 'pts_time,dts_time,flags' CSV lines",
       "if BROKEN: keyframe search fails",
       needs=["hevc_open.mp4"], kind="canary")
def _(ctx):
    src = ctx.src("hevc_open.mp4")
    out = ffm.run(["ffprobe", "-v", "quiet", "-read_intervals", "0%1", "-select_streams", "v:0", "-show_packets",
                   "-show_entries", "packet=pts_time,dts_time,flags", "-of", "csv=p=0", "-i", src.path]).stdout
    first = out.split()[0] if out.split() else ""
    return bool(re.match(r"^-?\d+\.\d+,-?\d+\.\d+,K", first)), f"first line: {first!r}"


@probe("codec-name-as-encoder",
       "the stubs are encoded with '-c:v <source codec name>' (hevc → libx265, h264 → libx264...)",
       "if BROKEN: map codec names to encoders explicitly in video-cut.sh",
       kind="canary")
def _(ctx):
    bad = []
    for codec in ("hevc", "h264"):
        p = ffm.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=d=0.1", "-c:v", codec, "-f", "null", "-"])
        if p.returncode:
            bad.append(codec)
    return not bad, "ok" if not bad else f"no default encoder for: {bad}"


@probe("suite-frame-matching", "real videos' frames are recognized by their picture: a duplicated frame must "
       "show even when little moves, and identical neighbouring frames must not raise a false alarm",
       "none (checks the suite: cases._trace)", kind="canary")
def _(ctx):
    class Src:
        generated = False

    def picture(x):  # a 4x4 bright square on a dark background, at column x
        rows = [bytearray([20] * ffm.THUMB_W) for _ in range(ffm.THUMB_H)]
        for r in rows[10:14]:
            r[x:x + 4] = bytes([150] * 4)
        return b"".join(rows)

    src, exp = Src(), list(range(1, 31))
    src.ids = [picture(x) for x in range(35)]
    dup = exp[:]
    dup[10] = dup[9]
    moving = cases._trace(src, [src.ids[i] for i in exp], exp)
    duplicated = cases._trace(src, [src.ids[i] for i in dup], exp)
    # A frame blended across a scene change is neither of the two, so not merely ambiguous.
    flat = lambda level: bytes([level]) * (ffm.THUMB_W * ffm.THUMB_H)
    src.ids = [flat(20)] * 11 + [flat(220)] * 24
    blended = cases._trace(src, [flat(110) if i == 11 else src.ids[i] for i in exp], exp)
    src.ids = [picture(0)] * 35
    still = cases._trace(src, src.ids[1:31], exp)
    bad = [name for name, ok in (("correct frames", moving == (exp, 0)), ("a duplicated frame", duplicated[0] == dup),
                                 ("a blended frame", blended[0] != exp),
                                 ("identical frames", still == (exp, 30))) if not ok]
    return not bad, f"wrong on: {', '.join(bad)}" if bad else "duplicate and blend seen, identical frames accepted and counted"
