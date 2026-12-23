"""Test videos: generated on the fly by ffmpeg (nothing binary is committed), cached per ffmpeg version.

Every generated video carries its frame number as a binary code in a band at the top (see ffm.py),
over a moving testsrc2 picture, plus an audio track unless stated otherwise: a tone whose pitch steps
every half second (TONE), so the audio's position in the source can be read back (ffm.tone_steps).

A cached source is regenerated when its recipe or the generating code changes (fingerprint), and a
cached frame table when the analysis code changes.
"""

import hashlib
import inspect
import json
import os
import pickle
import statistics

from . import ffm

DUR = 20  # seconds
# Pitch steps every 0.5s, each a different pitch (300, 340, ... Hz), so a step identifies its time.
TONE = "0.5*sin(2*PI*(300+40*floor(2*t))*t)"

# Frame-code band (frame number N, bit i = block i) stacked over a moving test picture.
def _video_graph(rate, dur, vfr=False):
    block = ffm.WIDTH // ffm.CODE_BITS
    g = (f"nullsrc=s={ffm.WIDTH}x{ffm.BAND_H}:r={rate}:d={dur},"
         f"geq=lum='16+219*mod(floor(N/pow(2,floor(X/{block}))),2)':cb=128:cr=128[band];"
         f"testsrc2=s={ffm.WIDTH}x{ffm.HEIGHT - ffm.BAND_H}:r={rate}:d={dur}[pic];"
         f"[band][pic]vstack=inputs=2,format=yuv420p")
    if vfr:
        # Drop every 13th frame (from the 6th): irregular gaps, i.e. VFR timestamps.
        g += ",select='not(eq(mod(n,13),5))'"
    return g + "[v]"


# keyint=57, not 56: x265 codes 5-frame mini-GOPs (4 B + 1 P), and with a multiple of 5 + 1 every
# keyframe lands on a mini-GOP boundary, leaving no leading frames. 57 makes the B-frames before each
# CRA keyframe coded after it (RASL), as in iPhone videos.
# ctu=32 (default 64) makes the source's parameter sets differ from those of the stubs video-cut.sh
# encodes with x265's defaults, as a camera's always do: the joins must cope with the mismatch.
X265 = "keyint=57:min-keyint=57:scenecut=0:open-gop=1:bframes=4:ctu=32:log-level=error"
HEVC_IPHONE = ["-c:v", "libx265", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p10le",
               "-x265-params", X265, "-tag:v", "hvc1", "-video_track_timescale", "19200"]
AAC = ["-c:a", "aac", "-b:a", "128k"]

# name → recipe. "gen": synthesised; "from": derived from another source by stream copy.
# "needs": encoders required (the source and its tests are skipped when missing).
# "xfail": checks expected to fail on this source (known limitations), with the reason.
RECIPES = {
    "hevc_open.mp4": dict(
        desc="iPhone-like: HEVC 10-bit, 4 B-frames, open GOP (CRA + RASL leading frames), 60 fps, "
             "timescale 19200, AAC (priming packets)",
        gen=dict(rate="60", video=HEVC_IPHONE, audio=AAC), needs=["libx265", "aac"]),
    "hevc_open_vfr.mp4": dict(
        desc="as hevc_open.mp4, with irregular frame gaps (VFR)",
        gen=dict(rate="60", vfr=True, video=HEVC_IPHONE, audio=AAC), needs=["libx265", "aac"]),
    "hevc_open.mkv": dict(desc="hevc_open.mp4 remuxed to Matroska (ms timestamps, some DTS N/A)",
                          from_="hevc_open.mp4"),
    "hevc_open.ts": dict(desc="hevc_open.mp4 remuxed to MPEG-TS (start_time 1.4s, in-band parameter sets)",
                         from_="hevc_open.mp4"),
    "hevc_rotated.mp4": dict(
        desc="hevc_open.mp4 flagged as rotated 90° (portrait phone video), with a title and creation date",
        from_="hevc_open.mp4", in_args=["-display_rotation", "90"],
        copy_args=["-metadata", "title=vctest rotated", "-metadata", "creation_time=2020-01-02T03:04:05.000000Z"]),
    "hevc_longaudio.mp4": dict(
        desc="as hevc_open.mp4, with audio lasting 3s longer than the video",
        gen=dict(rate="60", video=HEVC_IPHONE, audio=AAC, adur=DUR + 3), needs=["libx265", "aac"]),
    "hevc_shortaudio.mp4": dict(
        desc="as hevc_open.mp4, with audio ending at 8s (video: 20s)",
        gen=dict(rate="60", video=HEVC_IPHONE, audio=AAC, adur=8), needs=["libx265", "aac"]),
    "hevc_noaudio.mp4": dict(desc="hevc_open.mp4 without audio", from_="hevc_open.mp4", copy_args=["-an"]),
    "h264_closed.mp4": dict(
        desc="H.264 Main profile (the stubs use High: different parameter sets), 3 B-frames, "
             "closed GOP (IDR keyframes), 29.97 fps, AAC",
        gen=dict(rate="30000/1001", audio=AAC, video=[
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-profile:v", "main",
            "-x264-params", "keyint=50:min-keyint=50:scenecut=0:bframes=3"]),
        needs=["libx264", "aac"]),
    "h264_closed.mkv": dict(desc="h264_closed.mp4 remuxed to Matroska", from_="h264_closed.mp4"),
    "h264_open.mp4": dict(
        desc="H.264 open GOP: keyframes after the first are non-IDR recovery-point I-frames",
        gen=dict(rate="60", audio=AAC, video=[
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
            "-x264-params", "keyint=50:min-keyint=50:scenecut=0:open-gop=1"]),
        needs=["libx264", "aac"],
        xfail={"reencode": "known limitation: H.264 can only be joined at IDR frames, and this source "
                           "has none after the first frame, so ranges are re-encoded whole "
                           "(correct output, but not minimal re-encoding)"}),
    "h264_mixed_opus.mkv": dict(
        desc="as downloaded web videos: H.264 with IDR keyframes and one stray non-IDR one (the 3rd), "
             "1 B-frame, 29.97 fps, Opus, Matroska with a cover image",
        # open-gop makes x264's own keyframes (after keyint=95 frames) non-IDR; the forced ones are IDR, a
        # quarter of a frame early to be safe from rounding. Keyframes: 0, 80, 175 (non-IDR), 190, 270...
        # Not keyint=80: the picture order count (mod 16) would be 0 at the stray keyframe, where a join
        # mostly works by luck. At 175 it's 14 and a join there corrupts the output, as on real videos.
        gen=dict(rate="30000/1001", audio=["-c:a", "libopus", "-b:a", "96k"], cover=True, video=[
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-bf", "1",
            "-force_key_frames", ",".join(f"{(n - 0.25) * 1001 / 30000:.6f}" for n in (80, 190, 270, 350, 430, 510)),
            "-forced-idr", "1", "-x264-params", "keyint=95:min-keyint=1:scenecut=0:open-gop=1"]),
        needs=["libx264", "libopus"], non_idr=[175],
        xfail={"reencode": "known limitation: H.264 can only be joined at IDR frames: a cut starting right "
                           "before the non-IDR keyframe re-encodes up to the next one "
                           "(correct output, but not minimal re-encoding)"}),
    "h264_oneframe.mp4": dict(
        desc="a single H.264 frame at 0, no audio",
        gen=dict(rate="30", frames=1, audio=None, video=["-c:v", "libx264", "-preset", "veryfast"]),
        needs=["libx264"]),
    "h264_twoframes.mp4": dict(
        desc="two H.264 frames, no audio",
        gen=dict(rate="30", frames=2, audio=None, video=["-c:v", "libx264", "-preset", "veryfast"]),
        needs=["libx264"]),
    "av1.mp4": dict(
        desc="AV1 (SVT-AV1), 60 fps, AAC",
        gen=dict(rate="60", audio=AAC, video=[
            "-c:v", "libsvtav1", "-preset", "10", "-crf", "35", "-g", "60", "-pix_fmt", "yuv420p",
            "-svtav1-params", "lp=4"]),
        needs=["libsvtav1", "aac"]),
    "vp9.webm": dict(
        desc="VP9 in WebM, 60 fps, Opus",
        gen=dict(rate="60", audio=["-c:a", "libopus", "-b:a", "96k"], video=[
            "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-g", "60", "-b:v", "1M",
            "-pix_fmt", "yuv420p"]),
        needs=["libvpx-vp9", "libopus"]),
    # Long sources for the performance checks (12 x 20s = 4 min).
    "long_hevc.mp4": dict(desc="hevc_open.mp4 x 12, joined by stream copy (4 min)", from_="hevc_open.mp4",
                          repeat=12, perf_only=True),
    "long_hevc.mkv": dict(desc="long_hevc.mp4 remuxed to Matroska (no packet index: full scans are slow)",
                          from_="long_hevc.mp4", perf_only=True),
}


def _needs(name):
    r = RECIPES[name]
    return r.get("needs", []) + (_needs(r["from_"]) if "from_" in r else [])


def missing_encoders(name):
    return [e for e in _needs(name) if not ffm.has_encoder(e)]


def _generate(name, path, cache):
    r = RECIPES[name]
    tmp = path + ".part" + os.path.splitext(path)[1]
    if "gen" in r:
        g = r["gen"]
        cmd = ["ffmpeg", "-v", "error", "-y", "-filter_complex", _video_graph(g["rate"], DUR, g.get("vfr", False))]
        if g["audio"]:
            cmd += ["-f", "lavfi", "-i", f"aevalsrc=exprs='{TONE}':s=48000:d={g.get('adur', DUR)}", "-map", "0:a"]
        cmd += ["-map", "[v]"]
        if g.get("vfr"):
            cmd += ["-fps_mode", "passthrough"]
        if g.get("frames"):
            cmd += ["-frames:v", str(g["frames"])]
        if g.get("cover"):
            cover = path + ".cover.jpg"
            ffm.ok(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=160x120", "-frames:v", "1", cover])
            cmd += ["-attach", cover, "-metadata:s:t", "mimetype=image/jpeg"]
        cmd += g["video"] + (g["audio"] or []) + [tmp]
    else:
        src = ensure(r["from_"], cache).path
        if r.get("repeat"):
            lst = path + ".txt"
            with open(lst, "w") as f:
                f.write(f"file '{os.path.abspath(src)}'\n" * r["repeat"])
            cmd = ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", tmp]
        else:
            cmd = ["ffmpeg", "-v", "error", "-y"] + r.get("in_args", []) + ["-i", src, "-map", "0", "-c", "copy"] + r.get("copy_args", []) + [tmp]
    ffm.ok(cmd)
    os.replace(tmp, path)


def _code_hash(*objs):
    return hashlib.md5("".join(inspect.getsource(o) for o in objs).encode()).hexdigest()[:12]


def fingerprint(name):
    """Changes when the source's recipe (or one it derives from) or the generating code changes."""
    r = RECIPES[name]
    parts = [json.dumps(r, sort_keys=True, default=str), str(DUR), TONE,
             _code_hash(_video_graph, _generate), str((ffm.WIDTH, ffm.HEIGHT, ffm.BAND_H, ffm.CODE_BITS))]
    if "from_" in r:
        parts.append(fingerprint(r["from_"]))
    return hashlib.md5("|".join(parts).encode()).hexdigest()[:12]


class Source:
    """A video under test, with its decoded frame table (computed once, cached)."""

    def __init__(self, name, path, generated, desc="", xfail=None, perf_only=False, non_idr=None):
        self.name, self.path, self.generated = name, path, generated
        self.desc, self.xfail, self.perf_only = desc, xfail or {}, perf_only
        self.non_idr = non_idr  # frame numbers of the non-IDR keyframes, where only some are (None: n/a)

    def load(self, cache_dir):
        st = os.stat(self.path)
        # Keyed on the file and on the analysis code (this module and ffm.py): a change to either
        # recomputes the table.
        key = hashlib.md5(f"{os.path.abspath(self.path)}|{st.st_size}|{st.st_mtime}|"
                          f"{_code_hash(Source, ffm)}".encode()).hexdigest()
        tab = os.path.join(cache_dir, "tables", f"{self.name}.{key}.pkl")
        if os.path.exists(tab):
            with open(tab, "rb") as f:
                self.__dict__.update(pickle.load(f))
            return self
        d = {}
        d["st0"] = ffm.probe_float(self.path, "format=start_time")
        d["duration"] = ffm.probe_float(self.path, "format=duration")
        d["codec"] = ffm.probe_value(self.path, "stream=codec_name", "v:0")
        fr = ffm.probe_value(self.path, "stream=r_frame_rate", "v:0")
        num, _, den = fr.partition("/")
        d["fps"] = (int(num), int(den or 1)) if num.isdigit() and int(num) > 0 else None
        d["has_audio"] = bool(ffm.probe_value(self.path, "stream=codec_name", "a:0"))
        d["packets"] = ffm.packets(self.path)
        d["pts"] = ffm.frame_pts(self.path)
        d["ids"] = ffm.frame_codes(self.path) if self.generated else ffm.frame_thumbs(self.path)
        d["md5"] = ffm.frame_md5s(self.path)
        d["errors"] = ffm.decode_errors(self.path)
        d["audio_span"] = ffm.stream_span(self.path, "a:0") if d["has_audio"] else None
        d["tone"] = ffm.tone_steps(self.path) if d["has_audio"] and self.generated else None
        d["apkts"] = ffm.audio_packets(self.path) if d["has_audio"] else []
        if not (len(d["pts"]) == len(d["ids"]) == len(d["md5"])):
            raise RuntimeError(f"{self.name}: inconsistent frame counts "
                               f"({len(d['pts'])} pts, {len(d['ids'])} ids, {len(d['md5'])} md5)")
        iv = [b - a for a, b in zip(d["pts"], d["pts"][1:])]
        d["fdur"] = statistics.median(iv) if iv else (d["fps"][1] / d["fps"][0] if d["fps"] else 1 / 60)
        d["cfr"] = bool(iv) and max(iv) - min(iv) < d["fdur"] * 0.1
        os.makedirs(os.path.dirname(tab), exist_ok=True)
        with open(tab, "wb") as f:
            pickle.dump(d, f)
        self.__dict__.update(d)
        return self

    def decode_errors(self):
        """The source's own decode errors (a cut output may show them too)."""
        if "errors" not in self.__dict__:  # frame table cached before this field existed
            self.errors = ffm.decode_errors(self.path)
        return self.errors

    def frame_sizes(self):
        if "sizes" not in self.__dict__:
            self.sizes = ffm.frame_sizes(self.path)
        return self.sizes

    def rotation(self):
        if "rot" not in self.__dict__:
            self.rot = ffm.rotation(self.path)
        return self.rot

    def format_tags(self):
        if "tags" not in self.__dict__:
            self.tags = ffm.format_info(self.path)[1]
        return self.tags

    def audio_end(self):
        """End of the source's audio (raw time), None without audio."""
        if "audio_span" not in self.__dict__:  # frame table cached before this field existed
            self.audio_span = ffm.stream_span(self.path, "a:0") if self.has_audio else None
        return self.audio_span[1] if self.audio_span else None

    def keyframes(self):
        """(pts, dts) of keyframe packets, decode order."""
        return [(p[0], p[1]) for p in self.packets if p[2]]

    def has_leading_frames(self):
        """Open GOP: a packet decoded after a (non-first) keyframe but displayed before it."""
        pk = self.packets
        for i, p in enumerate(pk):
            if p[2] and i > 0 and any(q[0] < p[0] - ffm.EPS for q in pk[i + 1:i + 17]):
                return True
        return False


def ensure(name, cache_dir):
    """Generate (if not cached) and return the named source."""
    r = RECIPES[name]
    os.makedirs(os.path.join(cache_dir, "sources"), exist_ok=True)
    path = os.path.join(cache_dir, "sources", name)
    fp_file, fp = path + ".recipe", fingerprint(name)
    stale = not os.path.exists(fp_file) or open(fp_file).read().strip() != fp
    if not os.path.exists(path) or stale:
        _generate(name, path, cache_dir)
        with open(fp_file, "w") as f:
            f.write(fp + "\n")
    return Source(name, path, True, r["desc"], r.get("xfail"), r.get("perf_only", False),
                  r.get("non_idr"))


def external(path):
    return Source(os.path.basename(path), path, False, "external file (--source)")
