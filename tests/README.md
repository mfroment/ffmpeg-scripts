# video-cut.sh regression suite

Checks that `video-cut.sh` cuts frame-accurately and re-encodes only the head and tail stubs. It also
tracks which ffmpeg quirks the script works around, so the workarounds can be dropped when a new
ffmpeg fixes them.

No video files are committed. The test videos are generated with ffmpeg on first run and cached in
`tests/.cache/<ffmpeg version>/` (gitignored), next to their decoded frame tables and the run's
`report.json`.

## Running

```sh
python3 tests/run.py                  # everything (~3 min once cached; first run also generates the sources)
python3 tests/run.py --suite cases    # one suite: cases, quirks or perf (repeatable)
python3 tests/run.py -k mkv -v        # only names containing "mkv", every check shown
python3 tests/run.py --ffmpeg-dir ~/ffmpeg-9.0/bin   # test another ffmpeg build (own cache)
python3 tests/run.py --source ~/Videos/clip.mp4      # also run the cut cases on a real video
python3 tests/run.py --keep           # keep the cut outputs in the cache's out/ folder
python3 tests/run.py --clean          # regenerate this version's cache
```

Requires Python 3, bash, bc, and ffmpeg/ffprobe with libx265, libx264, libsvtav1, libvpx-vp9, aac and
libopus. A source whose encoder is missing is skipped. Exit status is 1 if anything is FAIL, BROKEN or
ERROR.

## What it checks

**Sources** (`vctest/sources.py`): synthetic videos built to reproduce real-world structures, such as an
iPhone-like HEVC with open GOP and B-frames, VFR, Matroska, MPEG-TS, H.264 closed and open GOP, AV1,
VP9, a rotated (portrait) video with metadata, audio longer than the video, no audio, and long files.
Dolby Vision can't be generated with ffmpeg: its path is tested on the HEVC sources with a copy of
the script patched on the fly to believe the source has Dolby Vision (`cases.DOVI_PATCH`). Nothing
test-only lives in the script. If the script's detection line changes, those cases report ERROR until
the patch is updated. Each frame carries its frame number as a binary band at the top of the
picture, so every output frame can be traced back to its source frame.

**Cut cases** (`vctest/cases.py`): cut points placed relative to each source's real keyframes (on a
keyframe, in the seek "blind spot" before one, mid-GOP, one frame around, within one GOP, end past
EOF, the `fN` syntax, a range holding no frame...). Checks per case:

| check | passes when |
|---|---|
| exit | the script succeeded (or cleanly refused an empty range) |
| frames | the output holds exactly the source frames displayed in [start, end), in order |
| decode | the output decodes without errors (other than the source's own) |
| reencode | re-encoded frames (decoded md5 differs from the source's) ≤ head stub + tail stub |
| timing | frame times match the source's, the container duration isn't short, no "Non-monotonic DTS" |
| audio | audio starts and ends with the video (±50ms: copied audio starts on a packet boundary); for an end past the last frame, ends at that end or at the audio's own end if sooner |
| picture | every frame has the source's size, and the rotation flag is kept |
| metadata | the source's title and creation date are kept |
| container | an output with another extension than the input's is written in that container |
| dovi | (Dolby Vision cases) the "Dolby Vision dropped" warning is printed exactly when a stub is re-encoded |

Statuses:

- **PASS**: all checks passed.
- **FAIL**: a check failed. This is a regression.
- **XFAIL**: a known limitation (listed as `xfail` in the source's recipe) still shows. The output is
  correct, but not optimal.
- **XPASS**: a known limitation no longer shows. Check why (a new ffmpeg, or a script fix), then
  remove the `xfail` entry.

**Quirk probes** (`vctest/quirks.py`): each one reproduces, in isolation, one ffmpeg behaviour the
script works around, and names the workaround.

- **PRESENT**: the quirk is still there, so the workaround is still needed.
- **GONE**: the quirk no longer reproduces, so the workaround may be removable.
- **N/A**: the probe couldn't run.

**Canaries**: check ffmpeg output formats the script parses (`trace_headers` lines, ffprobe CSV,
encoder names). OK, or **BROKEN**: the script's parsing needs updating.

**Performance** (`vctest/perf.py`): cuts near the start, middle and end of long files must cost about
the same, and must never scan the whole file (counted by tracing the script with `bash -x`).

## Moving to a new ffmpeg

1. `python3 tests/run.py --ffmpeg-dir <new build's bin>`. Each version gets its own cache, so the old
   results stay in place for comparison.
2. **FAIL / BROKEN**: the new version changed something the script relies on. Fix the script.
3. **GONE**: try removing or simplifying the named workaround in `video-cut.sh`. Re-run the whole
   suite: the cut cases are the real safety net, a probe only says a workaround *may* be unneeded.
   Keep the workaround if older ffmpeg versions must still be supported.
4. **XPASS**: remove the `xfail` entry from the recipe once confirmed.

When fixing a new edge case in the script, add a cut case or a source that reproduces it. When adding
a workaround for an ffmpeg quirk, add a probe for it.
