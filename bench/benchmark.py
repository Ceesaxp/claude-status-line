#!/usr/bin/env python3
"""
Benchmark harness for status_line.py.

The status line is re-executed as a fresh `python3` process on every render,
so per-render latency is what the user feels. This harness measures it two ways:

  1. end-to-end  — spawn `python3 status_line.py < fixture.json` (real per-render
                   cost, includes interpreter startup + all file/subprocess work)
  2. in-process  — import the module and time generate(data) only (isolates the
                   script's own work, where the optimizations land; strips the
                   fixed interpreter-startup noise that masks small wins)

It runs against an ISOLATED $HOME populated with realistic fixtures, so it never
touches your real ~/.claude and exercises the exact paths being optimized
(settings.json reads, rate_history.jsonl reads, transcript grep, git branch).

Usage:
  python3 bench/benchmark.py                      # default sweep
  python3 bench/benchmark.py --iters 200 --sizes 100 1000 10000
  python3 bench/benchmark.py --json results.json  # machine-readable for the PR

Compare HEAD vs a branch:
  git stash && python3 bench/benchmark.py --json before.json
  git stash pop && python3 bench/benchmark.py --json after.json
"""

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
STATUS_LINE = REPO / "status_line.py"


# ---------------------------------------------------------------------------
# Fixture construction
# ---------------------------------------------------------------------------

def build_home(home: Path, rate_lines: int, transcript_lines: int,
               session_id: str, prompt_count: int) -> dict:
    """Populate an isolated $HOME and return the stdin payload that points at it."""
    claude = home / ".claude"
    (claude / "data" / "sessions").mkdir(parents=True, exist_ok=True)

    # settings.json with an env block (read by _get_env / effort fallback)
    (claude / "settings.json").write_text(json.dumps({
        "env": {"CLAUDE_CODE_EFFORT_LEVEL": "high"},
    }), encoding="utf-8")

    # rate_history.jsonl — N lines across a few interleaved sessions.
    # The LAST line carries our (sid, pc) so record_rate_snapshot dedups and
    # never appends during the run (keeps iterations identical).
    rate_file = claude / "data" / "rate_history.jsonl"
    with rate_file.open("w", encoding="utf-8") as f:
        sids = [f"sess-{i}" for i in range(5)]
        for i in range(rate_lines):
            sid = sids[i % len(sids)]
            f.write(json.dumps({
                "ts": "2026-06-25T10:00:00+00:00",
                "sid": sid,
                "pc": (i // len(sids)) + 1,
                "5h_pct": min(99.0, (i % 50) + 1.0),
                "7d_pct": min(99.0, (i % 90) + 1.0),
            }) + "\n")
        # Guarantee a dedup hit for the live payload's (sid, pc).
        f.write(json.dumps({
            "ts": "2026-06-25T10:00:00+00:00", "sid": session_id,
            "pc": prompt_count, "5h_pct": 42.0, "7d_pct": 88.0,
        }) + "\n")

    # Session file (created_at + prompt_count) under home fallback location.
    (claude / "data" / "sessions" / f"{session_id}.json").write_text(json.dumps({
        "created_at": "2026-06-25T09:30:00+00:00",
        "session_id": session_id,
        "prompt_count": prompt_count,
    }), encoding="utf-8")

    # Transcript JSONL — most lines are noise; the effort line sits near the end
    # so backward-scan optimizations look good and forward grep pays full cost.
    transcript = claude / f"transcript-{session_id}.jsonl"
    with transcript.open("w", encoding="utf-8") as f:
        for i in range(transcript_lines):
            f.write(json.dumps({
                "type": "user",
                "message": {"role": "user", "content": f"filler message {i}"},
            }) + "\n")
        f.write(json.dumps({
            "type": "system",
            "content": "<local-command-stdout>Set model to Opus 4.6 with high effort</local-command-stdout>",
        }) + "\n")
        f.write(json.dumps({
            "type": "user", "message": {"role": "user", "content": "last"},
        }) + "\n")

    return {
        "model": {"display_name": "Opus 4.6 (1M context)"},
        "transcript_path": str(transcript),
        "session_id": session_id,
        "workspace": {"current_dir": str(REPO), "project_dir": str(REPO)},
        "context_window": {
            "used_percentage": 6,
            "context_window_size": 1000000,
            "current_usage": {
                "input_tokens": 12000,
                "cache_creation_input_tokens": 40000,
                "cache_read_input_tokens": 380000,
            },
        },
        "rate_limits": {
            "five_hour": {"used_percentage": 42.0, "resets_at": 9999999999},
            "seven_day": {"used_percentage": 88.0, "resets_at": 9999999999},
        },
    }


# ---------------------------------------------------------------------------
# Timing
# ---------------------------------------------------------------------------

def summarize(samples_s: list[float]) -> dict:
    ms = sorted(s * 1000 for s in samples_s)
    n = len(ms)
    return {
        "n": n,
        "min": ms[0],
        "median": statistics.median(ms),
        "mean": statistics.fmean(ms),
        "p95": ms[min(n - 1, int(n * 0.95))],
        "max": ms[-1],
    }


def time_subprocess(payload: dict, env: dict, iters: int, warmup: int) -> dict:
    blob = json.dumps(payload).encode()
    cmd = [sys.executable, str(STATUS_LINE)]
    for _ in range(warmup):
        subprocess.run(cmd, input=blob, capture_output=True, env=env)
    samples = []
    for _ in range(iters):
        t0 = time.perf_counter()
        r = subprocess.run(cmd, input=blob, capture_output=True, env=env)
        samples.append(time.perf_counter() - t0)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.decode())
    return summarize(samples)


def time_in_process(payload: dict, home: Path, iters: int, warmup: int) -> dict:
    """Import status_line under the isolated HOME and time generate() only."""
    # RATE_HISTORY_FILE etc. are computed from Path.home() at import time.
    os.environ["HOME"] = str(home)
    sys.path.insert(0, str(REPO))
    import importlib
    mod = importlib.import_module("status_line")
    importlib.reload(mod)  # re-bind module-level Path.home() constants to temp HOME
    for _ in range(warmup):
        mod.generate(dict(payload))
    samples = []
    for _ in range(iters):
        t0 = time.perf_counter()
        mod.generate(dict(payload))
        samples.append(time.perf_counter() - t0)
    return summarize(samples)


# ---------------------------------------------------------------------------

def fmt_row(label: str, s: dict) -> str:
    return (f"  {label:<22} median {s['median']:7.2f}ms   "
            f"p95 {s['p95']:7.2f}ms   min {s['min']:7.2f}ms   mean {s['mean']:7.2f}ms")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--iters", type=int, default=80)
    ap.add_argument("--warmup", type=int, default=5)
    ap.add_argument("--sizes", type=int, nargs="+", default=[100, 1000, 10000],
                    help="rate_history.jsonl line counts to sweep")
    ap.add_argument("--transcript", type=int, default=4000,
                    help="transcript JSONL line count")
    ap.add_argument("--json", type=str, default=None)
    args = ap.parse_args()

    print(f"status_line.py benchmark  (py {sys.version.split()[0]}, "
          f"{args.iters} iters, {args.warmup} warmup)")
    print(f"transcript={args.transcript} lines\n")

    results = {"meta": {"iters": args.iters, "transcript": args.transcript,
                        "python": sys.version.split()[0]}, "sizes": {}}

    for size in args.sizes:
        tmp = Path(tempfile.mkdtemp(prefix=f"slbench-{size}-"))
        try:
            payload = build_home(tmp, rate_lines=size, transcript_lines=args.transcript,
                                 session_id="bench-sid", prompt_count=12)
            env = dict(os.environ)
            env["HOME"] = str(tmp)
            env.pop("CLAUDE_CODE_EFFORT_LEVEL", None)
            env.pop("CLAUDE_CODE_AUTO_COMPACT_WINDOW", None)

            sub = time_subprocess(payload, env, args.iters, args.warmup)
            inp = time_in_process(payload, tmp, args.iters, args.warmup)

            print(f"rate_history = {size:>6} lines")
            print(fmt_row("end-to-end (subproc)", sub))
            print(fmt_row("generate() in-proc", inp))
            print()
            results["sizes"][str(size)] = {"subprocess": sub, "in_process": inp}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=2))
        print(f"wrote {args.json}")


if __name__ == "__main__":
    main()
