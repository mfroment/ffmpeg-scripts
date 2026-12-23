# video-cut.sh regression suite

Checks that `video-cut.sh` cuts frame-accurately and re-encodes only the head and tail stubs. It also
tracks which ffmpeg quirks the script works around, so the workarounds can be dropped when a new
ffmpeg fixes them.

No video files are committed. The test videos are generated with ffmpeg on first run and cached in
`tests/.cache/<ffmpeg version>/` (gitignored), next to their decoded frame tables and the last full
run's `report.json` (a partial run writes `report-partial.json`). A cached video is regenerated when
its recipe or the generating code changes, and a frame table when the analysis code changes.

## Running

```sh
python3 tests/run.py                  # everything (~3 min once cached; first run also generates the sources)
python3 tests/run.py --suite cases    # one suite: cases, quirks or perf (repeatable)
python3 tests/run.py -k mkv -v        # only names containing "mkv", every check shown
python3 tests/run.py --ffmpeg-dir ~/ffmpeg-9.0/bin   # test another ffmpeg build (own cache)
python3 tests/run.py --source ~/Videos/clip.mp4      # also run the cut cases on a real video
python3 tests/run.py --keep           # keep the cut outputs in the cache's out/ folder
python3 tests/run.py --clean          # regenerate this version's cache
python3 tests/run.py --set-baseline   # full run, recorded as the validated baseline if nothing failed
```

Requires Python 3, bash, bc, and ffmpeg/ffprobe with libx265, libx264, libsvtav1, libvpx-vp9, aac and
libopus. A source whose encoder is missing is skipped.

Exit status: 1 if anything is FAIL, BROKEN or ERROR (or `--set-baseline` was refused); otherwise 2 if ffmpeg isn't the validated major
version (see below); otherwise 0.

## The validated baseline

`tests/baseline.json` (versioned) records the ffmpeg the script was last fully validated with, and
the status of every case, quirk and perf check it gave. Every run:

- prints **ATTENTION** at the start and the end when ffmpeg's major version differs from the
  baseline's (or can't be read, as for git snapshots), and then exits with 2 even if everything
  passed. A new major version gets a deliberate review instead of slipping in with a system update.
  A different version with the same major is only noted.
- ends with an "Against the baseline" section: every status that changed (e.g. `PRESENT → GONE`,
  `PASS → FAIL`), and, on a full run, cases that appeared or disappeared (the generated sources depend
  on the ffmpeg that makes them, so a new version can add or drop a few cases).

After reviewing a full run on a new ffmpeg, `--set-baseline` records it (refused on a partial run,
when something failed, or when a source was skipped for a missing encoder: the baseline must cover
everything). Commit the updated `baseline.json` with any script changes it called for.

## What it checks

**Sources** (`vctest/sources.py`): synthetic videos built to reproduce real-world structures, such as an
iPhone-like HEVC with open GOP and B-frames, VFR, Matroska, MPEG-TS, H.264 closed and open GOP, AV1,
VP9, H.264 + Opus in Matroska with one stray non-IDR keyframe and a cover image (like downloaded web
videos), a rotated (portrait) video with metadata, audio longer or shorter than the video, no audio, a
single frame, two frames, and long files.
Dolby Vision can't be generated with ffmpeg: its path is tested on the HEVC sources with a copy of
the script patched on the fly to believe the source has Dolby Vision (`cases.DOVI_PATCH`). Nothing
test-only lives in the script. If the script's detection line changes, those cases report ERROR until
the patch is updated. Each frame carries its frame number as a binary band at the top of the
picture, so every output frame can be traced back to its source frame. The audio is a tone whose
pitch steps every half second, each step a different pitch, so the audio's position can be read back
too.

**Cut cases** (`vctest/cases.py`): cut points placed relative to each source's real keyframes (on a
keyframe, a few ms before or after one, in the seek "blind spot" before one, mid-GOP, one frame
around, within one GOP, end past EOF, the first and last frames, an end on or just after the last
frame from early on (most of the file must still be copied), the `fN` syntax, a range holding no
frame, across or after the end of the audio, a cut shorter than one audio packet, an audio packet
starting a hair before the first frame or at the end, an MPEG-TS audio packet with side data...). A source with too few keyframes for those (a short
external video) still gets the cases that don't depend on keyframes, with a note. Also on one source:
arguments the script must refuse (invalid time, inverted range, an output that is a directory or is
the input, also through a symlink or a hard link: the input must stay intact), and a cut whose final
write fails (an existing output must stay byte-identical, the temp directory removed). Checks per
case:

| check | passes when |
|---|---|
| exit | the script succeeded (or cleanly refused an empty range) |
| frames | the output holds exactly the source frames displayed in [start, end), in order. On real videos (`--source`), frames are recognized by their picture: "N visually ambiguous" counts those a near-identical neighbour matched as well, assumed right |
| decode | the output decodes without errors (other than the source's own) |
| reencode | re-encoded frames (decoded md5 differs from the source's) ≤ head stub + tail stub |
| timing | frame times match the source's, the container duration isn't short, no "Non-monotonic DTS" |
| audio | audio starts and ends with the video (±50ms: copied audio starts on a packet boundary), or ends with the source's audio if sooner; for an end past the last frame, ends at that end or at the audio's own end if sooner; no audio track exactly when no source audio packet starts within the cut (audio ended, or a cut shorter than one packet). The number of audio packets is exactly the source's within the cut |
| sync | (generated sources) the tone's pitch steps fall where they did relative to the video (±5ms), none missing: the audio is the right part of the source's. Shown as `--` (not measurable) for cuts holding no step |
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
the same (the slowest at most twice the fastest; run one at a time), cuts of everything but the last
frame and of the last frame only must copy, not re-encode, and no cut may read the whole file (any
ffprobe packet or frame read without `-read_intervals`) or re-encode from more than 60s before its
own start (both found by tracing the script with `bash -x`). On the 4-minute test files the timing
check only catches gross regressions; the two trace checks are the real guard for multi-hour files.

## Moving to a new ffmpeg

1. `python3 tests/run.py --ffmpeg-dir <new build's bin>` (or just `python3 tests/run.py` once the
   system ffmpeg is updated). Each version gets its own cache, so the old results stay in place for
   comparison. Start from the "Against the baseline" section.
2. **FAIL / BROKEN**: the new version changed something the script relies on. Fix the script.
3. **GONE**: try removing or simplifying the named workaround in `video-cut.sh`. Re-run the whole
   suite: the cut cases are the real safety net, a probe only says a workaround *may* be unneeded.
   Keep the workaround if older ffmpeg versions must still be supported.
4. **XPASS**: remove the `xfail` entry from the recipe once confirmed.
5. When the new version is the one in use: `python3 tests/run.py --set-baseline`, and commit
   `baseline.json`.

When fixing a new edge case in the script, add a cut case or a source that reproduces it. When adding
a workaround for an ffmpeg quirk, add a probe for it.
