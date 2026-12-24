#!/usr/bin/env python3
"""Aggregate per-suite JSON results into summary.json and a human-readable report.md scorecard."""

import argparse
import datetime
import glob
import json
import os
import sys


def format_metrics(metrics: dict) -> str:
    if not metrics:
        return "-"
    parts = []
    for k, v in list(metrics.items())[:6]:
        if isinstance(v, float):
            parts.append(f"{k}={v:.2f}")
        elif isinstance(v, (dict, list)):
            continue
        else:
            parts.append(f"{k}={v}")
    return ", ".join(parts) if parts else "-"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-dir", required=True)
    ap.add_argument("--profile", required=True)
    ap.add_argument("--track", default="")
    ap.add_argument("--table-am", required=True)
    ap.add_argument("--reference-am", default="heap")
    ap.add_argument("--server-version", default="unknown")
    ap.add_argument("--engine-name", default="")
    ap.add_argument("--engine-commit", default="")
    ap.add_argument("--run-label", default="")
    ap.add_argument("--hardware-info", default="")
    ap.add_argument("--environment-info", default="")
    ap.add_argument("--quick", action="store_true")
    args = ap.parse_args()

    suites_dir = os.path.join(args.run_dir, "suites")
    suite_files = sorted(glob.glob(os.path.join(suites_dir, "*.json")))

    results = []
    for sf in suite_files:
        with open(sf, "r", encoding="utf-8") as f:
            results.append(json.load(f))

    counts = {"PASS": 0, "FAIL": 0, "SKIP": 0, "WARN": 0}
    total_dur = 0.0
    for r in results:
        st = r.get("status", "FAIL").upper()
        counts[st] = counts.get(st, 0) + 1
        total_dur += float(r.get("duration_sec", 0.0))

    summary = {
        "schema_version": 2,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "track": args.track or args.profile,
        "profile": args.profile,
        "quick_mode": args.quick,
        "engine_name": args.engine_name or "PostgreSQL",
        "engine_commit": args.engine_commit,
        "run_label": args.run_label,
        "hardware_info": args.hardware_info,
        "environment_info": args.environment_info,
        "table_am": args.table_am,
        "reference_am": args.reference_am,
        "server_version": args.server_version,
        "total_suites": len(results),
        "counts": counts,
        "total_duration_sec": round(total_dur, 2),
        "overall_status": "PASS" if counts.get("FAIL", 0) == 0 else "FAIL",
        "suites": results,
    }

    summary_path = os.path.join(args.run_dir, "summary.json")
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)

    lines = [
        "# PostgreSQL Engine End-to-End Verification Scorecard",
        "",
        f"- **Generated (UTC):** `{summary['generated_at']}`",
        f"- **Track / Profile:** `{summary['track']}` / `{args.profile}` (`quick={args.quick}`)",
        f"- **Engine:** `{summary['engine_name']}`" + (f" (`{args.engine_commit}`)" if args.engine_commit else ""),
        f"- **Table Access Method:** `{args.table_am}` (reference: `{args.reference_am}`)",
        f"- **Server Version:** `{args.server_version}`",
    ]
    if args.hardware_info:
        lines.append(f"- **Hardware:** `{args.hardware_info}`")
    if args.environment_info:
        lines.append(f"- **Environment:** `{args.environment_info}`")
    lines.extend([
        f"- **Overall Verdict:** **{summary['overall_status']}** — "
        f"`{counts['PASS']}` PASS, `{counts['FAIL']}` FAIL, `{counts['WARN']}` WARN, `{counts['SKIP']}` SKIP "
        f"(total `{total_dur:.1f}s`)",
        "",
        "## Suite Results",
        "",
        "| Suite | Layer | Status | Time (s) | Summary | Key Metrics |",
        "|---|---|---|---:|---|---|",
    ])

    for r in results:
        sid = r.get("suite_id", "unknown")
        layer = r.get("layer", "-")
        st = r.get("status", "FAIL")
        dur = float(r.get("duration_sec", 0.0))
        summ = str(r.get("summary", "")).replace("|", "\\|").replace("\n", " ")
        met = format_metrics(r.get("metrics", {})).replace("|", "\\|")
        badge = {"PASS": "PASS", "FAIL": "**FAIL**", "SKIP": "SKIP", "WARN": "WARN"}.get(st, st)
        lines.append(f"| `{sid}` | {layer} | {badge} | {dur:.1f} | {summ} | `{met}` |")

    failed = [r for r in results if r.get("status") == "FAIL"]
    if failed:
        lines.extend(["", "## Failure Details", ""])
        for r in failed:
            sid = r["suite_id"]
            log_rel = f"logs/{sid}.log"
            lines.append(f"### `{sid}`")
            lines.append(f"- **Summary:** {r.get('summary', '')}")
            lines.append(f"- **Log:** `{log_rel}`")
            if r.get("metrics"):
                lines.append("```json")
                lines.append(json.dumps(r["metrics"], indent=2))
                lines.append("```")
            lines.append("")

    report_path = os.path.join(args.run_dir, "report.md")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    print(f"Wrote {summary_path} and {report_path}")
    return 0 if summary["overall_status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
