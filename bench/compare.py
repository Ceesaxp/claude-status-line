#!/usr/bin/env python3
"""Render a before/after markdown table from two benchmark.py --json outputs.

  python3 bench/compare.py before.json after.json
"""
import json
import sys


def load(path):
    return json.loads(open(path).read())


def main():
    if len(sys.argv) != 3:
        sys.exit("usage: compare.py before.json after.json")
    before, after = load(sys.argv[1]), load(sys.argv[2])

    for metric, title in [("in_process", "`generate()` in-process (script work)"),
                          ("subprocess", "End-to-end per render (incl. interpreter startup)")]:
        print(f"\n### {title}\n")
        print("| rate_history | before (median) | after (median) | speedup |")
        print("|---|---|---|---|")
        for size in sorted(before["sizes"], key=int):
            b = before["sizes"][size][metric]["median"]
            a = after["sizes"][size][metric]["median"]
            speed = f"{b / a:.1f}×" if a else "—"
            print(f"| {int(size):,} lines | {b:.2f} ms | {a:.2f} ms | {speed} |")


if __name__ == "__main__":
    main()
