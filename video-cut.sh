#!/usr/bin/env bash

# video-cut.sh
#
# Cuts a segment from a video between specified start and end times, frame-accurately.
# Only the stubs between start and the next keyframe, and between the last keyframe and end, are
# re-encoded; everything in between is stream-copied, so the cost doesn't grow with the cut's length.
# The audio is cut to match the final video duration. (Strategy and ffmpeg pitfalls: see below.)
#
# Usage: ./video-cut.sh <start> <end> <input> [<output>]
#   <output> defaults to <input>_cut.<ext> if omitted
#
# Time formats accepted for <start> and <end> (positions from the start of the video, as players show):
#   123        plain seconds (integer or decimal, e.g. 88, 3.14)
#   mm:ss      minutes and seconds (e.g. 1:30)
#   hh:mm:ss   hours, minutes, seconds (e.g. 0:01:30)
#   p/q        exact rational seconds (e.g. 30000/1001)
#   fN         frame number, 0-indexed (e.g. f120). Note: for CFR videos only
# The output holds the frames displayed in [start, end): the frame at <end> is excluded. An end past
# the end of the video keeps the video to its last frame, and the audio to <end> or to its own end,
# whichever comes first (so an end past both keeps the natural ending). Audio that ends before the
# cut starts gives an output without audio (with a note).
#
# The output is refused if it is the input (also through a symlink or a hard link). An existing
# output is replaced only once the cut has succeeded.
#
# Kept: the first video and the first audio track, the file's metadata (creation date, location...),
# the rotation flag. Dropped: other tracks, subtitles, attachments (see the note above the cutting
# section), chapters (their times would not match the cut).
#
# Limitations:
#   - Dolby Vision: the re-encoded stubs can't carry it, so whenever a stub is re-encoded, the Dolby
#     Vision metadata is stripped from the whole output (with a warning), which then plays as its base
#     layer (e.g. HLG for iPhone videos). A cut with no re-encoded stub keeps it.
#   - H.264 open-GOP sources: the copy can only start on an IDR frame; with none in reach, the range
#     is re-encoded whole (correct, but slow on long ranges). See is_splice_point.
#
# Requires bash 4+, ffmpeg/ffprobe (written against 8.0), bc, awk.

die() { echo "Error: $*" >&2; exit 1; }
for cmd in ffmpeg ffprobe bc awk; do
    command -v "$cmd" >/dev/null || die "'$cmd' is required but not installed."
done

if [ "$#" -lt 3 ] || [ "$#" -gt 4 ]; then
    echo "Usage: $0 start_time end_time input [output]"
    exit 1
fi

start_arg=$1
end_arg=$2
input_file=$3
[ -f "$input_file" ] || die "input file '$input_file' not found."
# Intermediate files are written in the input's container (= extension), except Matroska joins (see
# the note on part_ext below).
ext="${input_file##*.}"
if [ "$#" -eq 4 ]; then
    output_file=$4
else
    output_file="${input_file%.*}_cut.${ext}"
fi
# -ef: same file (device + inode), whatever the path: also catches symlinks and hard links to the input.
[ "$output_file" -ef "$input_file" ] && die "output would overwrite the input."
[ -d "$output_file" ] && die "output '$output_file' is a directory."

# Ensure bc output always has a leading zero before the decimal point.
# bc outputs ".333" for values < 1; ffmpeg 6.x rejects that format.
fix_leading_zero() {
    sed 's/^\./0./;s/^-\./-0./'
}

# Evaluate a bc expression to microseconds (ffmpeg's own time resolution). bc truncates, so the
# result is at most 1µs early, far inside the 0.5ms boundary margin used everywhere below.
# (Don't round to milliseconds: at 60fps, f1 = 0.016667s would become 0.017s, past frame 1.)
calc_time() {
    echo "scale=6; $1" | bc | fix_leading_zero
}

# First value of a stream field. "head -n1" matters: for MPEG-TS, ffprobe lists each stream twice
# (under its program and under the streams), which would give "hevc\nhevc".
probe_stream() {
    ffprobe -v error -select_streams "$1" -show_entries "stream=$2" -of default=nw=1:nk=1 "$input_file" | head -n1
}

# Frame rate as "num/den" (e.g. "30000/1001"): used for fN inputs and the half-frame margin.
fps_frac=$(probe_stream v:0 r_frame_rate)
fps_num="${fps_frac%%/*}"
fps_den="${fps_frac##*/}"
if [[ -z "$fps_den" || "$fps_den" == "$fps_frac" ]]; then fps_den=1; fi

# Convert a time argument to decimal seconds.
convert_to_seconds() {
    local input="$1" n='[0-9]+([.][0-9]+)?'

    # ---- fN: frame number ----
    if [[ "$input" =~ ^f([0-9]+)$ ]]; then
        local frame="${BASH_REMATCH[1]}"
        if ! [[ "$fps_num" =~ ^[1-9][0-9]*$ ]]; then
            echo "Error: could not read frame rate from '$input_file'." >&2; exit 1
        fi
        calc_time "$frame * $fps_den / $fps_num"
        return
    fi

    # ---- p/q: exact rational seconds ----
    if [[ "$input" =~ ^([0-9]+)/([1-9][0-9]*)$ ]]; then
        calc_time "${BASH_REMATCH[1]} / ${BASH_REMATCH[2]}"
        return
    fi

    # ---- hh:mm:ss, mm:ss, or plain seconds ----
    if [[ "$input" =~ ^$n$ ]]; then echo "$input"
    elif [[ "$input" =~ ^([0-9]+):($n)$ ]]; then
        echo "${BASH_REMATCH[1]} * 60 + ${BASH_REMATCH[2]}" | bc | fix_leading_zero
    elif [[ "$input" =~ ^([0-9]+):([0-9]+):($n)$ ]]; then
        echo "${BASH_REMATCH[1]} * 3600 + ${BASH_REMATCH[2]} * 60 + ${BASH_REMATCH[3]}" | bc | fix_leading_zero
    else
        echo "Error: invalid time format: '$input'" >&2; exit 1
    fi
}

# Parse start/end times (exit inside $(...) only leaves the subshell: check the result)
start_time=$(convert_to_seconds "$start_arg") || exit 1
end_time=$(convert_to_seconds "$end_arg") || exit 1

# Guard against empty or inverted range
if [ "$(echo "$end_time <= $start_time" | bc -l)" -eq 1 ]; then
    die "end time ($end_arg) must be strictly greater than start time ($start_arg)."
fi

# Video codec and time base ("num/den"; usually 1/N, but not necessarily).
src_codec=$(probe_stream v:0 codec_name)
[ -n "$src_codec" ] && [ "$src_codec" != "N/A" ] || die "no video stream in '$input_file'."
tb_frac=$(probe_stream v:0 time_base)
tb_num="${tb_frac%%/*}" tb_den="${tb_frac##*/}"
has_audio=0
[ -n "$(probe_stream a:0 codec_name)" ] && has_audio=1
# Dolby Vision (configuration record in the stream's side data): see Limitations above.
has_dovi=0
ffprobe -v error -select_streams v:0 -show_entries stream_side_data=side_data_type -of csv=p=0 "$input_file" |
    grep -qi 'dovi\|dolby' && has_dovi=1

# Re-encoder for the stubs: the source codec's default encoder (hevc → libx265, h264 → libx264...)
# at -crf 18, except:
# - av1: prefer libsvtav1 over the reference libaom-av1 (which crawls at ~0.003x). Cap it with
#   lookahead=0:lp=4: uncapped, its per-thread buffers peak ~5GB at 4K (enough to crash WSL);
#   capped, the footprint is resolution-bound (~2GB).
# - vp9: libvpx only honours -crf as constant quality with -b:v 0 (otherwise CRF is capped by a
#   default bitrate).
# Encoders without -crf (e.g. prores, mpeg2video) ignore it and use their defaults.
case "$src_codec" in
    av1) video_encoder="libsvtav1"; enc_opts=(-svtav1-params "lookahead=0:lp=4") ;;
    vp9) video_encoder="libvpx-vp9"; enc_opts=(-b:v 0) ;;
    *) video_encoder="$src_codec"; enc_opts=() ;;
esac
# (-strict -2 allows experimental encoders, kept from earlier versions.)
mux_opts=(-strict -2)


# ---------------------------------------------------------------------------------------------------
# Strategy: only the stubs that cannot be stream-copied are re-encoded.
#
#   start        K1                                  K2      end
#     |--- head --|============ stream copy ===========|-tail--|
#     re-encoded                                       re-encoded
#
#   K1 = first keyframe displayed at/after start, K2 = last keyframe displayed at/before end.
#   The copy holds every packet *displayed* in [K1, T), where T is the earliest display time among
#   the packets decoded from K2 on (T = K2 for closed GOPs; a bit earlier for open GOPs, whose RASL
#   frames display before K2 but need it to decode). The tail stub re-encodes [T, end).
#
# ffmpeg pitfalls this avoids (all hit on B-frame / open-GOP sources such as iPhone HEVC):
#   - Decoded frames' pkt_dts_time lags their real PTS by the decoder delay: keyframes are located from
#     the demuxed packets' K flag and PTS instead (no decoding needed, fast).
#   - The mp4 demuxer seeks by DTS (decode time), which precedes the PTS: "-ss X" can land on a keyframe
#     *displayed after* X, and the frames in between are lost (undecodable leading frames), even with
#     accurate seeking. So every seek targets the DTS of a keyframe displayed at/before the wanted time.
#   - In stream copy, output -ss/-to also compare DTS, so a keyframe exactly at the seek point is
#     dropped (even "-ss 0" loses the first GOP). The copy instead selects packets by PTS with the
#     noise bitstream filter, independent of -ss/-to semantics.
#   - Timestamps are rounded differently by ffprobe (6 decimals), ffmpeg (microseconds) and the stream
#     time base, so no boundary is compared for exact equality: margins of half a frame / 0.5 ms
#     (a frame within the margin of a boundary counts as being *at* it).
#
# Two timelines: ffprobe, filters and bitstream filters see raw timestamps, while ffmpeg's -ss/-to are
# positions from the file's start_time (ffmpeg adds it to -ss). They only coincide when start_time is
# 0 (usual for mp4/mkv, not for MPEG-TS, e.g. 1.4s). Everything below works on raw timestamps (*_abs,
# *_pts, *_dts); pos() converts to an -ss/-to position.
#
# Seeks are always fast demuxer seeks (input -ss) straight to the needed keyframe; at most one GOP is
# decoded beyond each stub. If the demuxer snaps to an earlier keyframe (e.g. sparse mkv cues), the
# result is still exact, just slower.
# ---------------------------------------------------------------------------------------------------

# Half a frame: margin between frames (e.g. to keep a keyframe out of the stub before it).
# Falls back to 5ms if the frame rate is unknown (0/0).
if [[ "$fps_num" =~ ^[1-9][0-9]*$ ]]; then
    half_frame=$(echo "scale=10; $fps_den / ($fps_num * 2)" | bc | fix_leading_zero)
else
    half_frame=0.005
fi
# Rounding margin for timestamps that should be equal (well below any frame interval).
eps=0.0005

# bc helpers: lt a b → true if a < b; add EXPR → value of the expression
lt() { [ "$(echo "$1 < $2" | bc -l)" -eq 1 ]; }
add() { echo "scale=10; $*" | bc -l | fix_leading_zero; }

# File start offset (raw timestamp of position 0)
st0=$(ffprobe -v error -show_entries format=start_time -of default=nw=1:nk=1 "$input_file" | head -n1)
[[ "$st0" =~ ^-?[0-9]+([.][0-9]+)?$ ]] || st0=0
start_abs=$(add "$start_time + $st0")
end_abs=$(add "$end_time + $st0")
# Raw end of the file (container duration; may be unknown). Bounds the packet searches below, and
# catches a start past the end early, before any probing.
dur=$(ffprobe -v error -show_entries format=duration -of default=nw=1:nk=1 "$input_file" | head -n1)
if [[ "$dur" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
    dur_abs=$(add "$dur + $st0")
    lt "$start_abs" "$dur_abs" || die "start time ($start_arg) is past the end of the video."
else
    dur_abs=""
fi

# Raw timestamp → -ss/-to position (clamped at 0: before the start means from the start)
pos() { local p; p=$(add "$1 - $st0"); lt "$p" 0 && p=0; echo "$p"; }

# Temp files go in a private directory next to the output (same filesystem, and not the current
# directory, which may be anywhere); removed on exit, whatever happens.
tmpdir=$(mktemp -d "$(dirname -- "$output_file")/.video-cut.XXXXXX") || die "cannot create a temp directory."
trap 'rm -rf -- "$tmpdir"' EXIT
temp_head="$tmpdir/head.$ext"
temp_mid="$tmpdir/mid.$ext"
temp_tail="$tmpdir/tail.$ext"
temp_video="$tmpdir/video.$ext"
temp_audio="$tmpdir/audio.$ext"
temp_list="$tmpdir/list.txt"

# List video packets as "pts dts flags" in decode order (file order), for the raw-timestamp window
# [from, to], or the whole file if from is empty. DTS replaced by PTS when N/A (some mkv packets);
# packets without PTS are skipped (can't be placed on the display timeline).
probe_packets() {
    local -a iv=()
    [ -n "$1" ] && iv=(-read_intervals "$1%$2")
    ffprobe -v quiet "${iv[@]}" -select_streams v:0 -show_packets \
        -show_entries packet=pts_time,dts_time,flags -of csv=p=0 -i "$input_file" |
        awk -F',' '$1 != "N/A" { print $1, ($2 != "N/A" ? $2 : $1), $3 }'
}

# Probe packets around raw time $1, widening the window until the awk program $2 (given -v t=$1)
# prints something. Windows of ±60s, then ±600s, cover any sane GOP length; the last resort scans the
# whole file, which is slow on multi-hour files (mkv has no packet index: the whole file is read).
# So stop widening once the side(s) of t the search depends on ($3: "after" = forward only,
# "before" = both, as those need a packet after t too) are already covered up to the file's ends:
# e.g. "no keyframe after a start in the last GOP" must not trigger a full scan.
# The awk program gets eof=1 when the window reaches the end of the file: a "before t" search then
# can't require a packet after t (there is none after the last frame).
probe_around() {
    local t=$1 prog=$2 dir=$3 out w from to eof
    for w in 60 600 ""; do
        if [ -n "$w" ]; then
            from=$(add "$t - $w") to=$(add "$t + $w")
            eof=0; [ -n "$dur_abs" ] && ! lt "$to" "$dur_abs" && eof=1
            out=$(probe_packets "$from" "$to" | awk -v t="$t" -v e="$eps" -v eof="$eof" "$prog")
        else
            out=$(probe_packets | awk -v t="$t" -v e="$eps" -v eof=1 "$prog")
        fi
        [ -n "$out" ] && { echo "$out"; return; }
        [ -n "$w" ] && [ -n "$dur_abs" ] || continue
        lt "$to" "$dur_abs" && continue     # forward side not covered yet: widen
        [ "$dir" = "after" ] && return      # forward side covered to the end: nothing there
        lt "$st0" "$from" || return         # both sides covered: the whole file was seen
    done
}

# awk programs over probe_packets output ($1 pts, $2 dts, $3 flags; t = target time, e = eps).
# "Before t" searches require a packet displayed after t, proving the window really covers t
# (otherwise a later keyframe could be missed and the window should be widened), or a window reaching
# the end of the file (eof): e.g. an end on the last frame, or a start on it.
# Last keyframe displayed at/before t: "pts dts"
AWK_KF_AT_OR_BEFORE='$3 ~ /K/ && $1 <= t + e { p = $1; d = $2 } $1 > t + e { seen = 1 }
    END { if (p != "" && (seen || eof)) print p, d }'
# Keyframes displayed at/after t, earliest first (max 20): "pts dts" lines
AWK_KFS_AT_OR_AFTER='$3 ~ /K/ && $1 >= t - e { print $1, $2; if (++n >= 20) exit }'
# Number of frames displayed in [t, u)
AWK_COUNT_IN='$1 >= t - e && $1 < u - e { n++ } END { print n + 0 }'
# T for the keyframe displayed at t: the earliest display time among the packets from it on, in
# decode order. Leading frames follow their keyframe closely in decode order: 64 packets is ample.
AWK_T_FROM_KF='$3 ~ /K/ && $1 >= t - e && $1 <= t + e { on = 1; m = $1 } on && $1 < m { m = $1 }
    on && ++n > 64 { exit } END { if (on) print m }'
# Last display time in the window (m == "": an unset m compares as 0, which would skip a lone frame at 0)
AWK_LAST_PTS='m == "" || $1 > m { m = $1 } END { if (m != "") print m }'
# First display time at/after t (packets are in decode order: take the minimum)
AWK_FIRST_AT_OR_AFTER='$1 >= t - e && (m == "" || $1 < m) { m = $1 } END { if (m != "") print m }'

# Can the copy start at this keyframe K1 (pts $1, dts $2)? H.264 marks open-GOP recovery-point I-frames
# as keyframes too, but splicing onto a non-IDR picture after foreign frames breaks the decoder's
# picture order (POC) derivation → frames output backwards/duplicated. So for H.264, only IDR frames
# (NAL type 5) qualify; read the NAL types of that one packet (no decoding). HEVC CRA frames are fine:
# the parameter-set change at the join starts a new coded video sequence.
# If none of the 20 candidates qualifies (H.264 open-GOP sources with rare IDRs), the range is
# re-encoded whole: correct, but slow on long ranges.
is_splice_point() {
    [ "$src_codec" != "h264" ] && return 0
    # The demuxer may land on an earlier keyframe (mkv seeks by PTS cues): scan up to this one's PTS.
    # trace_headers prints a packet's "Packet: ... pts N" line (in time base units), then its NAL units.
    ffmpeg -v info -nostats -ss "$(pos "$(add "$2 + $eps")")" -to "$(pos "$(add "$1 + 1")")" -copyts \
        -i "$input_file" -map 0:v:0 -c copy -bsf:v trace_headers -f null - 2>&1 |
        awk -v t="$1" -v tbn="$tb_num" -v tbd="$tb_den" -v e="$eps" '
            /Packet:/ { if (cur) exit
                        match($0, /pts -?[0-9]+/); p = substr($0, RSTART + 4, RLENGTH - 4) * tbn / tbd
                        cur = (p >= t - e && p <= t + e); next }
            /nal_unit_type/ { if (cur && $NF == 5) idr = 1 }
            END { exit !(cur && idr) }'
}

# First candidate ("pts dts" lines on stdin) that is a splice point.
first_splice_point() {
    local p d
    while read -r p d; do is_splice_point "$p" "$d" && { echo "$p $d"; return; }; done
}

# Re-encode the frames displayed in raw [a, b) into $3.
# - Seeks (fast) to the DTS of the last keyframe displayed at/before a (+eps: ffprobe's 6-decimal DTS
#   may be a hair below the real one, and the demuxer would then pick the keyframe before).
# - -noaccurate_seek: ffmpeg's accurate seek would drop decoded frames before the seek point by its own
#   rules; the trim filter does the selection instead, on raw timestamps thanks to -copyts.
# - trim bounds are shifted by -eps so a frame within eps of a bound counts as at it (start included,
#   end excluded), as in the awk programs; then setpts rebases the stub to 0.
# - -fps_mode passthrough keeps the source frame timing (VFR-safe: no duplicated/dropped frames).
# - -noautorotate: by default ffmpeg applies the rotation flag (display matrix) to the decoded pixels
#   when re-encoding, while the copied part keeps the source's pixels + flag: in the joined output,
#   the copied part would then display sideways. Without autorotation, the stub keeps the source's
#   pixels and its rotation flag, like the copied part.
# - $4: bitstream filters for the output (comma-separated), if any.
reencode() {
    local a=$1 b=$2 out=$3 bsf=$4 k0_pts k0_dts seek
    local -a bsf_opts=() out_opts=("${mux_opts[@]}")
    [ -n "$bsf" ] && bsf_opts=(-bsf:v "$bsf")
    # The mp4/mov muxer otherwise picks its own track timescale; using the source's keeps the parts'
    # timestamps on the same grid, so the concat doesn't rescale (and round) them.
    [[ "${out,,}" =~ \.(mp4|mov|m4v)$ ]] && out_opts+=(-video_track_timescale "$tb_den")
    read -r k0_pts k0_dts < <(probe_around "$a" "$AWK_KF_AT_OR_BEFORE" before)
    if [ -z "$k0_pts" ]; then seek=0; else seek=$(pos "$(add "$k0_dts + $eps")"); fi
    ffmpeg -y -noautorotate -noaccurate_seek -ss "$seek" -copyts -i "$input_file" -map 0:v:0 \
        -vf "trim=start=$(add "$a - $eps"):end=$(add "$b - $eps"),setpts=PTS-STARTPTS" -fps_mode passthrough \
        -c:v "$video_encoder" "${enc_opts[@]}" -crf 18 "${stub_opts[@]}" "${bsf_opts[@]}" -an "${out_opts[@]}" "$out" ||
        die "re-encoding [$a, $b) failed."
}

# H.264/HEVC in mp4/mov/mkv store their parameter sets (SPS/PPS, + VPS for HEVC) once, in the header
# (avc1/hvc1; mkv: CodecPrivate). A concat keeps only the first part's header, so frames from the
# other parts would be decoded with the wrong parameter sets (re-encoder's vs. camera's) →
# corrupt/stuttering output. So, only when parts are joined, carry them in-band on every keyframe:
# the copied part converts with *_mp4toannexb (a no-op on sources already in-band, e.g. MPEG-TS);
# the encoder's output is already Annex B (the same filter would do nothing), so its headers are
# repeated with dump_extra. In mp4/mov, also switch to the sample entry that allows in-band parameter
# sets (avc3/hev1). Caveat: Apple players (QuickTime, iOS) may refuse hev1; others play it fine.
#
# Matroska keeps no DTS: when read back, a part's first packets have none (if its DTS were negative:
# B-frames), and the others are guessed from the reorder depth in the header (the first part's, after
# a concat). ffmpeg then fills in DTS = PTS, out of order, and "fixes" them at the join by moving
# PTS too (frames off by the reorder delay). So with mkv, the parts and the joined video are written
# as mp4 (which keeps DTS, and is the tested path above); only the final mux writes Matroska.
#
# Joined stubs are also encoded without B-frames (-bf 0, H.264/HEVC): decode times (DTS) must keep
# increasing across a join, and a stub's own reorder delay would make its first DTS fall before the
# previous part's last ones (the muxer then squashes them: "Non-monotonic DTS" warnings, container
# duration a few frames short). See also the head stub's DTS shift below. (With B-frames, the head
# stub's DTS start negative, and shifted further, the mp4 muxer's edit list drops its first frames.)
stub_opts=() stub_bsf="" mid_bsf="" tag_opts=() mid_tag_opts=()
join_tag_opts=() join_part_tag_opts=() join_stub_opts=() join_stub_bsf="" join_mid_bsf="" part_ext=$ext
case "$src_codec" in
    hevc) join_mid_bsf=",hevc_mp4toannexb" ;;
    h264) join_mid_bsf=",h264_mp4toannexb" ;;
esac
if [ -n "$join_mid_bsf" ]; then
    [ "${ext,,}" = "mkv" ] && part_ext=mp4
    case "$src_codec" in hevc) in_band_tag=hev1 ;; h264) in_band_tag=avc3 ;; esac
    [[ "${part_ext,,}" =~ ^(mp4|mov|m4v)$ ]] && join_part_tag_opts=(-tag:v "$in_band_tag")
    # (The output's own container decides its tag: its extension may differ from the input's.)
    [[ "${output_file,,}" =~ \.(mp4|mov|m4v)$ ]] && join_tag_opts=(-tag:v "$in_band_tag")
    join_stub_opts=(-bf 0 "${join_part_tag_opts[@]}") join_stub_bsf="dump_extra=freq=keyframe"
fi

# Dolby Vision: stripped from every part (RPUs + configuration record) as soon as one stub is
# re-encoded: a mix would signal Dolby Vision for frames without metadata. dovi_rpu=strip=1 does both.
dovi_bsf=""
if [ "$has_dovi" -eq 1 ]; then
    if ffmpeg -hide_banner -bsfs 2>/dev/null | grep -qx ' *dovi_rpu'; then
        dovi_bsf="dovi_rpu=strip=1"
    else
        echo "Warning: this ffmpeg has no dovi_rpu filter: Dolby Vision can't be stripped cleanly." >&2
    fi
fi
warn_dovi() {
    [ "$has_dovi" -eq 1 ] && echo "Warning: re-encoding stubs: Dolby Vision metadata dropped from the output (plays as its base layer, e.g. HLG)." >&2
}

# ---- Locate K1, K2, T (raw timestamps) ----
read -r k1_pts k1_dts < <(probe_around "$start_abs" "$AWK_KFS_AT_OR_AFTER" after | first_splice_point)

end_is_eof=0 tail_from=""
# (Probed around min(end, file end): an end far past the file would otherwise find no packets.)
last_t=$end_abs; [ -n "$dur_abs" ] && lt "$dur_abs" "$end_abs" && last_t=$dur_abs
last_pts=$(probe_around "$last_t" "$AWK_LAST_PTS" before)
if [ -z "$last_pts" ]; then
    die "could not read video packets from '$input_file'."
elif lt "$(add "$last_pts + $eps")" "$start_abs"; then
    die "start time ($start_arg) is past the last video frame."
elif lt "$(add "$last_pts + $eps")" "$end_abs"; then
    end_is_eof=1    # end is past the last frame: copy through to EOF, no tail stub
else
    # Any keyframe will do for K2 (no is_splice_point): the copy ends before it, and the tail stub
    # starts with its own keyframe, so nothing is ever decoded across a join at K2.
    read -r k2_pts k2_dts < <(probe_around "$end_abs" "$AWK_KF_AT_OR_BEFORE" before)
    [ -n "$k2_pts" ] && tail_from=$(probe_around "$k2_pts" "$AWK_T_FROM_KF" after)
fi

# First frame of the cut (the output's time 0). Also catches ranges holding no video frame at all:
# the video can start after the container's start_time (e.g. mpegts/mkv: ~20ms after the audio), so
# "f0 f1" can fall entirely before the first frame.
first_abs=$(probe_around "$start_abs" "$AWK_FIRST_AT_OR_AFTER" after)
if [ -z "$first_abs" ] || { [ "$end_is_eof" -eq 0 ] && ! lt "$first_abs" "$(add "$end_abs - $eps")"; }; then
    die "no video frame between $start_arg and $end_arg."
fi

# Decide: copy needs K1 < end and (EOF, or K1 < T so the copied part is non-empty).
use_copy=0
if [ -n "$k1_pts" ] && lt "$k1_pts" "$(add "$end_abs - $half_frame")"; then
    if [ "$end_is_eof" -eq 1 ]; then
        use_copy=1
    elif [ -n "$tail_from" ] && lt "$(add "$k1_pts + $half_frame")" "$tail_from"; then
        use_copy=1
    fi
fi

# Re-encode only the stubs, stream-copy the rest. If the range has no copyable span (shorter than
# about one GOP), re-encode it whole.
#
# Each step maps only the stream it needs (-map 0:v:0 / 0:a:0). Otherwise ffmpeg's default selection
# pulls in the subtitle track and transcodes a full-length webvtt→ass next to an input-seeked
# sub-second window, flooding the decoder and ballooning to tens of GB (WSL crash). Subs/attachments dropped.
# TODO: optionally carry them into the output when present — subtitles cut+shifted, attachments copied as-is.
if [ "$use_copy" -eq 0 ]; then
    warn_dovi
    reencode "$start_abs" "$end_abs" "$temp_video" "$dovi_bsf"
else
    parts=() part_durs=()
    # A stub is made only if frames are displayed in its range, as counted from the packets: e.g. mkv's
    # first frame can sit at 0.044s, so "start 0" vs K1 = 0.044 would otherwise give an empty head file,
    # which breaks the concat. (No time margin instead of the count: an end 5ms after K2 must still
    # keep the frame K2.)
    need_head=0 need_tail=0
    if lt "$(add "$start_abs + $eps")" "$k1_pts"; then
        n=$(probe_packets "$(add "$start_abs - 1")" "$(add "$k1_pts + 1")" |
            awk -v t="$start_abs" -v u="$k1_pts" -v e="$eps" "$AWK_COUNT_IN")
        [ "$n" -gt 0 ] && need_head=1
    fi
    if [ "$end_is_eof" -eq 0 ] && lt "$(add "$tail_from + $eps")" "$end_abs"; then
        n=$(probe_packets "$(add "$tail_from - 1")" "$(add "$end_abs + 1")" |
            awk -v t="$tail_from" -v u="$end_abs" -v e="$eps" "$AWK_COUNT_IN")
        [ "$n" -gt 0 ] && need_tail=1
    fi
    if [ $((need_head + need_tail)) -gt 0 ]; then
        warn_dovi
        stub_opts=("${join_stub_opts[@]}") stub_bsf="$join_stub_bsf" mid_bsf="$join_mid_bsf"
        # (In the copied part, dovi_rpu goes after *_mp4toannexb: placed before it, the joined output
        # was corrupt, as of ffmpeg 8.0.1.)
        [ -n "$dovi_bsf" ] && stub_bsf="$dovi_bsf${stub_bsf:+,$stub_bsf}" mid_bsf="$mid_bsf,$dovi_bsf"
        tag_opts=("${join_tag_opts[@]}") mid_tag_opts=("${join_part_tag_opts[@]}")
        temp_head="$tmpdir/head.$part_ext" temp_mid="$tmpdir/mid.$part_ext" temp_tail="$tmpdir/tail.$part_ext"
    fi

    # Head stub: its decode times must end before the copied part's first one, which precedes K1's
    # display time by the source's reorder delay (K1 PTS - DTS; the copy keeps it, see below). So shift
    # the stub's DTS earlier by that delay (it's the first part: nothing before it to collide with).
    # (The parts are never Matroska here, see above: its muxer would shift the whole stub later instead.)
    if [ "$need_head" -eq 1 ]; then
        head_bsf=$stub_bsf
        delay=$(add "$k1_pts - $k1_dts")
        lt 0 "$delay" && head_bsf+="${head_bsf:+,}setts=dts=DTS-round($delay/TB)"
        reencode "$start_abs" "$k1_pts" "$temp_head" "$head_bsf"
        parts+=("$temp_head") part_durs+=("$(add "$k1_pts - $first_abs")")
    fi

    # Middle: fast seek to K1's DTS (+eps, as in reencode); with -copyts the bitstream filters see raw
    # timestamps. noise drops every packet displayed outside [K1, T) (with half-frame margins): the
    # previous GOP's packets if the demuxer snapped earlier, K1's open-GOP leading frames, and K2's
    # GOP on. setts then rebases so K1 displays at 0; DTS is shifted by the same STARTPTS (not STARTDTS)
    # on purpose, to keep each packet's PTS-DTS reorder offset (K1's DTS becomes slightly negative,
    # as in the source).
    # Input -to stops reading soon after K2: everything kept is decoded before K2, and B-frame reorder
    # delays are far below the 2s margin.
    # Matroska stores no DTS: right after a seek, the demuxer gives the first packets (K1 and up to the
    # reorder depth) none. Fill them in: K1 at its reorder offset (K1 DTS - PTS, as probed over a
    # continuous read), the next ones 1 tick after the previous (the demuxer's later DTS start at K1's PTS).
    mid_dts="if(isnan(DTS)\\,if(N\\,PREV_OUTDTS+1\\,round($(add "$k1_dts - $k1_pts")/TB))\\,DTS-STARTPTS)"
    drop="lt(pts*tb\\,$(add "$k1_pts - $half_frame"))"
    to_opts=()
    if [ "$end_is_eof" -eq 0 ]; then
        drop+="+gte(pts*tb\\,$(add "$tail_from - $half_frame"))"
        to_opts=(-to "$(pos "$(add "$k2_pts + 2")")")
    fi
    # Same track timescale as the stubs (see reencode): the mp4 muxer would otherwise raise a coarse one
    # (mkv's 1/1000 → 1/16000), and the concat demuxer mis-scales the offset of parts whose time base
    # differs from the first part's (frames land seconds off).
    mid_mux_opts=()
    [[ "${temp_mid,,}" =~ \.(mp4|mov|m4v)$ ]] && mid_mux_opts=(-video_track_timescale "$tb_den")
    ffmpeg -y -ss "$(pos "$(add "$k1_dts + $eps")")" "${to_opts[@]}" -copyts -i "$input_file" -map 0:v:0 \
        -c:v copy -bsf:v "noise=drop=$drop,setts=pts=PTS-STARTPTS:dts=$mid_dts$mid_bsf" \
        "${mid_tag_opts[@]}" "${mid_mux_opts[@]}" -an "$temp_mid" || die "stream-copying the middle part failed."
    parts+=("$temp_mid") part_durs+=("$(add "$tail_from - $k1_pts")")

    [ "$need_tail" -eq 1 ] && { reencode "$tail_from" "$end_abs" "$temp_tail" "$stub_bsf"; parts+=("$temp_tail"); }

    if [ "${#parts[@]}" -eq 1 ]; then
        mv -- "${parts[0]}" "$temp_video"
    else
        temp_video="$tmpdir/video.$part_ext"
        # Bare file names: the concat demuxer resolves them relative to the list's directory.
        # Each part's duration is given: the concat demuxer starts the next part there. Otherwise it
        # takes the part's last frame + one frame duration, which is short when the next frame comes
        # later than that (VFR: a dropped frame just before the join), shifting all later frames early.
        # (The last part's duration doesn't matter: nothing follows it.)
        for i in "${!parts[@]}"; do
            echo "file '$(basename -- "${parts[i]}")'"
            [ "$i" -lt $((${#parts[@]} - 1)) ] && echo "duration ${part_durs[i]}"
        done > "$temp_list"
        ffmpeg -y -f concat -safe 0 -i "$temp_list" -c copy "${mid_tag_opts[@]}" "$temp_video" ||
            die "joining the parts failed."
    fi
fi

if [ "$has_audio" -eq 1 ]; then
    # Cut the audio to the video's span, taken from the source's frame timestamps: from the first frame
    # (first_abs, the output's time 0) to the first frame displayed at/after end. (Not from the joined
    # video's container duration: a container can misreport it, and the audio would be cut short or
    # long.) For an end past the last frame: to end itself, or to the audio's own end if sooner.
    if [ "$end_is_eof" -eq 1 ]; then
        audio_end_abs=$end_abs
    else
        audio_end_abs=$(probe_around "$end_abs" "$AWK_FIRST_AT_OR_AFTER" after)
    fi
    [ -n "$audio_end_abs" ] || die "could not locate the cut's frames."
    # Stream copy: starts on an audio packet boundary, the first packet at/after the first frame (A),
    # up to one audio frame later (e.g. 21ms for AAC). The output would place A at 0, with the first
    # frame: audio early by that much. So A is located first, the copy starts exactly on it (seek to
    # just before it: a seek exactly on it could drop it to rounding), and the final mux delays the
    # audio by A - first frame. A window of 10s after the first frame: if no audio packet starts there
    # (audio starting late), the copy starts at the first frame as before, without the delay.
    # (-F',': ffprobe adds a field for packets with side data, e.g. MPEG-TS: "1.582667,".)
    audio_first=$(ffprobe -v error -select_streams a:0 \
        -read_intervals "$(add "$first_abs - 1")%$(add "$first_abs + 10")" \
        -show_entries packet=pts_time -of csv=p=0 "$input_file" |
        awk -F',' -v t="$first_abs" -v e="$eps" '$1 != "N/A" && $1 >= t - e && (m == "" || $1 < m) { m = $1 }
            END { if (m != "") print m }')
    audio_delay=0 audio_from=$first_abs
    if [ -n "$audio_first" ]; then
        # Always seek to A, even when A is within eps *before* the first frame: a seek to the first
        # frame would drop A, and the next packet would then play a whole packet early. (No negative
        # delay in that case: under eps, inaudible.)
        audio_from=$(add "$audio_first - $eps")
        lt "$first_abs" "$audio_first" && audio_delay=$(add "$audio_first - $first_abs")
    fi
    audio_start=$(pos "$audio_from")
    # Up to end - eps: a packet starting within eps of the end counts as at it, so it's left out. Counted
    # from the actual seek position (pos clamps it at 0), else a cut from 0 would last eps too long.
    audio_duration=$(add "$audio_end_abs - $eps - $st0 - $audio_start")
    # No audio packet starts within the cut (shorter than one audio packet, e.g. a 1-frame cut at 60fps
    # vs 21ms AAC packets): there is nothing to copy.
    if ! lt "$eps" "$audio_duration"; then
        echo "Note: the cut is shorter than one audio packet: the output has no audio." >&2
        has_audio=0
    fi
fi
if [ "$has_audio" -eq 1 ]; then
    # Positions, not raw timestamps: ffmpeg handles start_time here.
    # Hybrid seek, as fast as an input seek: input pre-seek to 5s before, then an output seek over the
    # remaining 5s (audio packets are all keyframes). At 0 there is no seek at all, neither output nor
    # input: both go by DTS, and would drop the encoder-priming packets, which have negative timestamps
    # (AAC: 1-2 packets, marked to be skipped). For the input seek, that happens in mp4 when no video
    # packet has a negative DTS (no B-frames).
    audio_seek=$(add "$audio_start - 5"); lt "$audio_seek" 0 && audio_seek=0
    audio_ss=$(add "$audio_start - $audio_seek")
    ss_opts=(); lt 0 "$audio_ss" && ss_opts=(-ss "$audio_ss")
    in_ss_opts=(); lt 0 "$audio_seek" && in_ss_opts=(-ss "$audio_seek")
    ffmpeg -y "${in_ss_opts[@]}" -i "$input_file" -map 0:a:0 "${ss_opts[@]}" -t "$audio_duration" \
        -vn -c:a copy "$temp_audio" || die "cutting the audio failed."
    # Audio that ends before the cut starts: ffmpeg still succeeds, but writes a file with no packet
    # (mp4: no stream at all; mkv: a broken file), which the final mux can't use. Check one packet.
    if [ -z "$(ffprobe -v error -select_streams a:0 -read_intervals %+#1 -show_entries packet=pts_time \
            -of csv=p=0 "$temp_audio" 2>/dev/null)" ]; then
        echo "Note: the audio ends before the cut starts: the output has no audio." >&2
        has_audio=0
    fi
fi

# Final mux, always (a remux: cheap), so that:
# - the file's metadata (creation date, location, title...) comes from the source, not from the temp
#   files (the source is opened for that only: nothing is read from its streams); chapters are
#   dropped, as their times would not match the cut;
# - the output is written in the output's container, even if its extension differs from the input's.
# Written to a temp file (same directory, same extension: it picks the container), then moved into
# place: a failed or interrupted run leaves an existing output untouched.
audio_in=() audio_map=()
[ "$has_audio" -eq 1 ] && audio_in=(-itsoffset "$audio_delay" -i "$temp_audio") audio_map=(-map 1:a:0)
temp_out="$tmpdir/out.${output_file##*.}"
ffmpeg -y -i "$temp_video" "${audio_in[@]}" -i "$input_file" -map 0:v:0 "${audio_map[@]}" -c copy \
    -map_metadata "$((has_audio + 1))" -map_chapters -1 "${tag_opts[@]}" "$temp_out" ||
    die "writing '$output_file' failed."
mv -f -- "$temp_out" "$output_file" || die "writing '$output_file' failed."
