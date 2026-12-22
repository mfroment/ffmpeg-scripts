"""ffmpeg/ffprobe helpers shared by the test modules (stdlib only)."""

import json
import os
import re
import subprocess

# Same rounding margin as video-cut.sh: timestamps within EPS of a boundary count as at it.
EPS = 0.0005

# Generated videos carry their frame number as a binary code in a band at the top of the picture:
# CODE_BITS blocks of (WIDTH / CODE_BITS) x BAND_H px, white = 1. Big flat blocks survive lossy
# re-encoding, so every output frame can be traced back to its source frame exactly.
WIDTH, HEIGHT = 640, 360
BAND_H = 32
CODE_BITS = 16


def run(cmd, timeout=None, text=True):
    """Run a command, capturing output. Never raises on a non-zero exit."""
    return subprocess.run(cmd, capture_output=True, text=text, timeout=timeout)


def ok(cmd, timeout=None):
    """Run a command and raise with its stderr if it fails."""
    p = run(cmd, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"command failed ({p.returncode}): {' '.join(cmd)}\n{p.stderr[-2000:]}")
    return p


def version():
    out = run(["ffmpeg", "-version"]).stdout.splitlines()
    return out[0] if out else "unknown"


def version_slug():
    m = re.search(r"version (\S+)", version())
    return re.sub(r"[^A-Za-z0-9._-]", "_", m.group(1) if m else "unknown")


def has_encoder(name):
    out = run(["ffmpeg", "-hide_banner", "-encoders"]).stdout
    return re.search(rf"^\s*\S+\s+{re.escape(name)}\s", out, re.M) is not None


def probe_value(path, entries, select=None):
    """First value of e.g. entries='format=start_time' or 'stream=codec_name' (select='v:0')."""
    cmd = ["ffprobe", "-v", "error"]
    if select:
        cmd += ["-select_streams", select]
    cmd += ["-show_entries", entries, "-of", "default=nw=1:nk=1", path]
    lines = run(cmd).stdout.split()
    return lines[0] if lines else ""


def probe_float(path, entries, select=None, default=0.0):
    try:
        return float(probe_value(path, entries, select))
    except ValueError:
        return default


def packets(path, select="v:0"):
    """Packets in decode (file) order: list of (pts, dts, is_key, duration). DTS := PTS when N/A."""
    out = run(["ffprobe", "-v", "error", "-select_streams", select, "-show_packets",
               "-show_entries", "packet=pts_time,dts_time,duration_time,flags", "-of", "json", path]).stdout
    res = []
    for p in json.loads(out or "{}").get("packets", []):
        if "pts_time" not in p:
            continue
        pts = float(p["pts_time"])
        dts = float(p["dts_time"]) if "dts_time" in p else pts
        dur = float(p.get("duration_time", 0) or 0)
        res.append((pts, dts, "K" in p.get("flags", ""), dur))
    return res


def stream_span(path, select):
    """(first pts, end) of a stream from its packets: end = max(pts + duration). None if absent."""
    pk = packets(path, select)
    if not pk:
        return None
    return min(p[0] for p in pk), max(p[0] + p[3] for p in pk)


def frame_pts(path):
    """Display times of the decoded video frames, in output (presentation) order."""
    out = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_frames", "-show_entries",
               "frame=pts_time,best_effort_timestamp_time", "-of", "json", path]).stdout
    res = []
    for f in json.loads(out or "{}").get("frames", []):
        t = f.get("pts_time", f.get("best_effort_timestamp_time"))
        if t is not None:
            res.append(float(t))
    return res


def frame_md5s(path):
    """md5 of each decoded video frame (native pixel format), presentation order."""
    out = ok(["ffmpeg", "-v", "error", "-noautorotate", "-i", path, "-map", "0:v:0", "-fps_mode", "passthrough",
              "-f", "framemd5", "-"]).stdout
    return [l.rsplit(",", 1)[1].strip() for l in out.splitlines() if l and not l.startswith("#")]


def _raw_frames(path, vf, size):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-noautorotate", "-i", path, "-map", "0:v:0", "-fps_mode", "passthrough",
                          "-vf", vf, "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
    return [raw[i:i + size] for i in range(0, len(raw) - size + 1, size)]


def frame_codes(path):
    """Frame numbers decoded from the code band of a generated video, presentation order.
    [] if the band can't be read (e.g. frames of another size: wrongly rotated)."""
    vf = f"crop={WIDTH}:{BAND_H}:0:0,scale={CODE_BITS}:1:flags=area,format=gray"
    try:
        frames = _raw_frames(path, vf, CODE_BITS)
    except subprocess.CalledProcessError:
        return []
    return [sum(1 << i for i, b in enumerate(f) if b > 128) for f in frames]


def frame_sizes(path):
    """Distinct (width, height) of the decoded video frames (not rotated)."""
    out = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_frames",
               "-show_entries", "frame=width,height", "-of", "json", path]).stdout
    frames = json.loads(out or "{}").get("frames", [])
    return sorted({(f["width"], f["height"]) for f in frames if "width" in f})


def rotation(path):
    """Rotation flag (display matrix) of the video stream, in degrees; 0 if none."""
    out = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
               "stream_side_data=rotation", "-of", "csv=p=0", path]).stdout
    vals = [v for v in re.findall(r"-?\d+", out)]
    return int(vals[0]) if vals else 0


def format_info(path):
    """(format_name, {tag: value}) of a file."""
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=format_name:format_tags", "-of", "json",
               path]).stdout
    f = json.loads(out or "{}").get("format", {})
    return f.get("format_name", ""), f.get("tags", {})


THUMB_W, THUMB_H = 48, 27


def frame_thumbs(path):
    """Tiny grayscale thumbnails, for tracing frames of arbitrary (non-generated) videos."""
    vf = f"scale={THUMB_W}:{THUMB_H}:flags=area,format=gray"
    return _raw_frames(path, vf, THUMB_W * THUMB_H)


def _norm_err(line):
    return re.sub(r" @ 0x[0-9a-f]+", "", line.strip())


def decode_errors(path, ignore=()):
    """Video decode errors (lines on stderr), minus those in `ignore` (compared without the
    "@ 0x..." addresses: e.g. a source's own errors). Ignores the null muxer's 'non monotonically
    increasing dts' warnings: an artefact of rounding to ms time bases (mkv), present on sources too."""
    p = run(["ffmpeg", "-v", "error", "-noautorotate", "-i", path, "-map", "0:v:0", "-f", "null", "-"])
    skip = {_norm_err(l) for l in ignore}
    return [l for l in p.stderr.splitlines()
            if l.strip() and "non monotonically" not in l and _norm_err(l) not in skip]
