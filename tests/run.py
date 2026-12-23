#!/usr/bin/env python3
"""Regression suite for video-cut.sh. See tests/README.md.

usage: tests/run.py [--suite cases|quirks|perf ...] [--ffmpeg-dir DIR] [--source FILE ...]
                    [-k FILTER] [-j N] [-v] [--keep] [--clean] [--set-baseline]

Exit status: 0 all good, 1 something FAIL / BROKEN / ERROR, 2 nothing failed but ffmpeg isn't the
validated major version (tests/baseline.json): review the run, then --set-baseline.
"""

import argparse
import concurrent.futures
import json
import os
import shutil
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from vctest import baseline, cases, ffm, perf, quirks, sources  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    ap = argparse.ArgumentParser(description="Regression suite for video-cut.sh")
    ap.add_argument("--suite", action="append", choices=["cases", "quirks", "perf"],
                    help="suites to run (repeatable; default: all)")
    ap.add_argument("--ffmpeg-dir", help="directory holding the ffmpeg/ffprobe to test (put first in PATH, "
                                         "for this suite and for video-cut.sh)")
    ap.add_argument("--source", action="append", default=[],
                    help="also run the cut cases on this real video (repeatable; not cached)")
    ap.add_argument("-k", dest="filter", help="only cases/probes whose name contains this text")
    ap.add_argument("-j", type=int, default=3, help="cut cases run in parallel (default 3)")
    ap.add_argument("-v", action="store_true", help="show every check, not only failures")
    ap.add_argument("--keep", action="store_true", help="keep the cut outputs (in the cache's out/ folder)")
    ap.add_argument("--clean", action="store_true", help="delete this ffmpeg version's cache first")
    ap.add_argument("--set-baseline", action="store_true",
                    help="record this run as the validated baseline (full runs with nothing failed only)")
    a = ap.parse_args()
    suites = a.suite or ["cases", "quirks", "perf"]
    partial = bool(a.suite and set(a.suite) != {"cases", "quirks", "perf"}) or bool(a.filter or a.source)
    if a.set_baseline and partial:
        ap.error("--set-baseline needs a full run: no --suite subset, -k or --source")

    if a.ffmpeg_dir:
        os.environ["PATH"] = os.path.abspath(a.ffmpeg_dir) + os.pathsep + os.environ["PATH"]
    ver = ffm.version()
    cache = os.path.join(HERE, ".cache", ffm.version_slug())
    if a.clean and os.path.isdir(cache):
        shutil.rmtree(cache)
    out_dir = os.path.join(cache, "out")
    if os.path.isdir(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir)
    print(f"{ver}\n  ffmpeg: {shutil.which('ffmpeg')}\n  cache:  {cache}\n")
    base = baseline.load()
    attention, notes = baseline.version_notes(base)
    banner = "ATTENTION" if attention else "Note"
    for line in notes:
        print(f"{banner}: {line}")
    if notes:
        print()

    match = (lambda name: a.filter in name) if a.filter else (lambda name: True)
    report = {"ffmpeg": ver, "date": time.strftime("%Y-%m-%d %H:%M"), "cases": [], "quirks": [], "perf": []}
    failed = False
    skipped = []  # sources skipped (missing encoder): coverage incomplete

    # ---- Sources ----
    wanted = set()
    if "cases" in suites:
        wanted |= {n for n, r in sources.RECIPES.items() if not r.get("perf_only")}
    if "quirks" in suites:
        wanted |= {n for p in quirks.PROBES for n in p.needs if match(p.name)}
    if "perf" in suites:
        wanted |= {n for n, r in sources.RECIPES.items() if r.get("perf_only")}
    srcs = {}
    print("Sources")
    for name in sources.RECIPES:
        if name not in wanted:
            continue
        miss = sources.missing_encoders(name)
        if miss:
            print(f"  SKIP  {name}: missing encoder(s) {', '.join(miss)}")
            skipped.append(name)
            continue
        t0 = time.time()
        try:
            srcs[name] = sources.ensure(name, cache).load(cache)
        except Exception as e:  # noqa: BLE001
            print(f"  ERROR {name}: {e}")
            failed = True
            continue
        s = srcs[name]
        warn = ""
        if name.startswith("hevc_open") and not s.has_leading_frames():
            warn = "  WARNING: no open-GOP leading frames: doesn't exercise what it should"
        print(f"  {name:20s} {len(s.pts):6d} frames  {time.time() - t0:5.1f}s  {s.desc}{warn}")
    ext = []
    for path in a.source:
        try:
            ext.append(sources.external(path).load(cache))
            print(f"  {ext[-1].name:20s} {len(ext[-1].pts):6d} frames  (external)")
        except Exception as e:  # noqa: BLE001
            print(f"  ERROR {path}: {e}")
            failed = True
    print()

    # ---- Cut cases ----
    lock = threading.Lock()
    counts = {}

    def run_cases(case_list, title, key, workers=None):
        nonlocal failed
        if not case_list:
            return
        print(title)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers or max(1, a.j)) as ex:
            futs = {ex.submit(cases.run_case, c, out_dir): c for c in case_list}
            for fut in concurrent.futures.as_completed(futs):
                try:
                    case, checks, el, out = fut.result()
                except Exception as e:  # noqa: BLE001
                    with lock:
                        print(f"  ERROR  {futs[fut].id}: {e}")
                        counts["ERROR"] = counts.get("ERROR", 0) + 1
                        failed = True
                    continue
                st = cases.status(case, checks)
                counts[st] = counts.get(st, 0) + 1
                failed |= st == "FAIL"
                with lock:
                    print(f"  {st:6s} {case.id:42s} {case.start_arg:>12s} → {case.end_arg:<12s} {el:5.1f}s")
                    for c, (good, detail) in checks.items():
                        if a.v or good is False or (st == "XPASS" and c in case.src.xfail):
                            mark = {True: "ok", False: "FAILED", None: "--"}[good]
                            print(f"           {c:9s} {mark:6s} {detail}")
                    if st in ("XFAIL", "XPASS"):
                        for c, why in case.src.xfail.items():
                            print(f"           ({why})" if st == "XFAIL" else
                                  f"           known limitation lifted? {c}: {why}")
                report[key].append({"case": case.id, "start": case.start_arg, "end": case.end_arg, "status": st,
                                    "seconds": round(el, 2), "checks": {c: [g, d] for c, (g, d) in checks.items()}})
                if not a.keep and st in ("PASS", "XFAIL"):
                    for f in (out, out + ".log"):
                        if os.path.isdir(f):  # (the output-is-a-directory case)
                            shutil.rmtree(f)
                        elif os.path.exists(f):
                            os.remove(f)
        print()

    if "cases" in suites:
        cl = [c for s in list(srcs.values()) + ext if not s.perf_only for c in cases.make_cases(s) if match(c.id)]
        for s in list(srcs.values()) + ext:
            if getattr(s, "reduced", False):
                print(f"Note: {s.name} has fewer than 7 keyframes: only the cases that don't depend on "
                      "keyframes run on it.")
        run_cases(cl, "Cut cases", "cases")

    # ---- Quirk probes / canaries ----
    if "quirks" in suites:
        qdir = os.path.join(out_dir, "quirks")
        os.makedirs(qdir, exist_ok=True)

        class Ctx:
            def src(self, name):
                return srcs[name]

            def tmp(self, name):
                return os.path.join(qdir, name)

        for kind, title in (("quirk", "ffmpeg quirks (PRESENT = workaround still needed)"),
                            ("canary", "Canaries (output formats video-cut.sh parses, the suite's own frame matching)")):
            print(title)
            for p in quirks.PROBES:
                if p.kind != kind or not match(p.name):
                    continue
                if any(n not in srcs for n in p.needs):
                    st, detail = "N/A", "needed source unavailable"
                else:
                    try:
                        res, detail = p.fn(Ctx())
                        if kind == "quirk":
                            st = {True: "PRESENT", False: "GONE", None: "N/A"}[res]
                        else:
                            st = "OK" if res else "BROKEN"
                    except Exception as e:  # noqa: BLE001
                        st, detail = "ERROR", str(e).splitlines()[0]
                failed |= st in ("BROKEN", "ERROR")
                counts[st] = counts.get(st, 0) + 1
                print(f"  {st:8s} {p.name}: {detail}")
                if st == "GONE":
                    print(f"           → workaround may be removable: {p.workaround}")
                elif a.v or st in ("BROKEN", "ERROR"):
                    print(f"           {p.what}\n           workaround: {p.workaround}")
                report["quirks"].append({"probe": p.name, "kind": kind, "status": st, "detail": detail,
                                         "what": p.what, "workaround": p.workaround})
            print()

    # ---- Performance ----
    if "perf" in suites:
        longs = [s for s in srcs.values() if s.perf_only]
        run_cases([c for s in longs for c in perf.make_cases(s) if match(c.id)],
                  "Performance: cuts on long files", "perf", workers=1)
        print("Performance: cost independent of the cut's position")
        for name, good, detail in perf.timing_checks(report["perf"]):
            st = "PASS" if good else "FAIL"
            failed |= not good
            counts[st] = counts.get(st, 0) + 1
            print(f"  {st:6s} {name}: {detail}")
            report["perf"].append({"check": name, "status": st, "detail": detail})
        print()
        print("Performance: no whole-file packet scans")
        for s in longs:
            for name, good, detail in perf.scan_checks(s, out_dir):
                if not match(name):
                    continue
                st = "PASS" if good else "FAIL"
                failed |= not good
                counts[st] = counts.get(st, 0) + 1
                print(f"  {st:6s} {name}: {detail}")
                report["perf"].append({"check": name, "status": st, "detail": detail})
        print()

    # A partial run doesn't overwrite the last full run's report.
    report_path = os.path.join(cache, "report-partial.json" if partial else "report.json")
    with open(report_path, "w") as f:
        json.dump(report, f, indent=1)

    diffs = baseline.differences(base, report, partial)
    if base is not None:
        print(f"Against the baseline ({baseline.short(base['ffmpeg'])}, {base['date']})" + (" (only what ran)" if partial else ""))
        for line in diffs or ["no differences"]:
            print(f"  {line}")
        print()
    print("Summary: " + ", ".join(f"{n} {k}" for k, n in sorted(counts.items())))
    print(f"Report: {report_path}")
    if skipped:
        print(f"Incomplete: {len(skipped)} source(s) skipped (missing encoders): {', '.join(skipped)}")
    for line in notes if attention else []:
        print(f"ATTENTION: {line}")
    if a.set_baseline:
        if failed or skipped:
            print("Baseline NOT updated: " + ("something failed." if failed else
                                               "sources were skipped (install the missing encoders)."))
            return 1
        else:
            baseline.save(report)
            print(f"Baseline updated: {baseline.PATH}")
            return 0
    return 1 if failed else 2 if attention else 0


if __name__ == "__main__":
    sys.exit(main())
