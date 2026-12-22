"""The validated baseline: the ffmpeg version the script was last fully checked against, and the
statuses it gave (tests/baseline.json, versioned).

A run on another ffmpeg major version is flagged (exit status 2 when nothing failed), and every run
lists what differs from the baseline, so a new ffmpeg gets a deliberate review. After that review,
`run.py --set-baseline` records the new state.
"""

import json
import os
import re

from . import ffm

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "baseline.json")


def major(version_line):
    """Major version from an `ffmpeg -version` first line ("ffmpeg version 8.0.1-3ubuntu2 ...",
    "ffmpeg version n9.1 ..."), or None for builds without one (git snapshots: "N-12345-g...")."""
    m = re.search(r"version n?(\d+)\.", version_line)
    return int(m.group(1)) if m else None


def short(version_line):
    """"8.0.1-3ubuntu2" from "ffmpeg version 8.0.1-3ubuntu2 Copyright ..."."""
    m = re.search(r"version (\S+)", version_line)
    return m.group(1) if m else version_line


def load():
    if not os.path.exists(PATH):
        return None
    with open(PATH) as f:
        return json.load(f)


def version_notes(base):
    """(attention, lines): attention is True when ffmpeg's major version isn't the baseline's."""
    ver = ffm.version()
    probe_ver = (ffm.run(["ffprobe", "-version"]).stdout.splitlines() or ["unknown"])[0]
    lines = []
    if major(probe_ver) != major(ver):
        lines.append(f"ffprobe {short(probe_ver)} isn't the same major version as ffmpeg: check PATH.")
    if base is None:
        return True, lines + [f"no baseline ({PATH}): run a full suite, review it, then --set-baseline."]
    cur, ref = major(ver), major(base["ffmpeg"])
    if cur is None or cur != ref:
        lines.append(f"ffmpeg {cur if cur is not None else '(unknown version)'} is not the validated "
                     f"major version {ref} ({short(base['ffmpeg'])}, validated {base['date']}). Review every "
                     "difference listed at the end, and the GONE quirks, before relying on this ffmpeg.")
        return True, lines
    if ver != base["ffmpeg"]:
        lines.append(f"validated on {short(base['ffmpeg'])}, running {short(ver)} (same major version).")
    return False, lines


def statuses(report):
    """{section: {name: status}} from a run's report."""
    return {
        "cases": {c["case"]: c["status"] for c in report["cases"]},
        "perf": {c.get("case") or c["check"]: c["status"] for c in report["perf"]},
        "quirks": {q["probe"]: q["status"] for q in report["quirks"]},
    }


def differences(base, report, partial):
    """Lines describing how this run's statuses differ from the baseline's. A partial run (some
    suites, -k, --source) only compares what it ran."""
    if base is None:
        return []
    cur, ref = statuses(report), base["statuses"]
    out = []
    for section in ("cases", "perf", "quirks"):
        c, r = cur[section], ref.get(section, {})
        for name in sorted(set(c) & set(r)):
            if c[name] != r[name]:
                out.append(f"{section}: {name}: {r[name]} → {c[name]}")
        if not partial:
            new, gone = sorted(set(c) - set(r)), sorted(set(r) - set(c))
            if new:
                out.append(f"{section}: {len(new)} not in the baseline: {_some(new)}")
            if gone:
                out.append(f"{section}: {len(gone)} in the baseline but not run: {_some(gone)}")
    return out


def _some(names, n=6):
    return ", ".join(names[:n]) + (f", ... ({len(names) - n} more)" if len(names) > n else "")


def save(report):
    data = {"ffmpeg": report["ffmpeg"], "date": report["date"][:10], "statuses": statuses(report)}
    with open(PATH, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True, ensure_ascii=False)
        f.write("\n")
