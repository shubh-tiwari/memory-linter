from __future__ import annotations

import os
import sys

from .core import BULLET_RE, Report, Violation


def _c(code: str) -> str:
    return code if sys.stdout.isatty() and not os.environ.get("NO_COLOR") else ""


R, Y, G, D, B, X = (_c(c) for c in ("\033[31m", "\033[33m", "\033[32m", "\033[2m", "\033[1m", "\033[0m"))


def format_violation(v: Violation, color: bool = True) -> str:
    r, y, d, b, x = (R, Y, D, B, X) if color else ("",) * 5
    head = f"{r}✖ ERROR{x}" if v.severity == "error" else f"{y}⚠ WARN{x}"
    lines = [f"{head} {b}[{v.rule}]{x} {v.message}"]
    for i, f in enumerate(v.facts):
        branch = "└──" if i == len(v.facts) - 1 and not v.fix else "├──"
        when = f" {d}({f.date}){x}" if f.date else ""
        text = BULLET_RE.sub("", f.text).replace(f"({f.date})", "").strip() if f.date else BULLET_RE.sub("", f.text)
        text = text if len(text) < 80 else text[:77] + "…"
        lines.append(f"  {branch} {d}{f.where:<14}{x} \"{text}\"{when}")
    if v.fix:
        lines.append(f"  └── {d}Fix:{x} {v.fix}")
    return "\n".join(lines)


def print_report(report: Report, quiet_warnings: bool = False) -> None:
    for v in report.errors + ([] if quiet_warnings else report.warnings):
        print(format_violation(v) + "\n")
    n_err, n_warn = len(report.errors), len(report.warnings)
    mark = f"{R}✖{X}" if n_err else f"{G}✔{X}"
    active = sum(not f.past for f in report.facts)
    print(
        f"{mark} {len(report.facts)} facts ({active} active) validated | "
        f"{R if n_err else ''}{n_err} error{'s' * (n_err != 1)}{X} | {n_warn} warning{'s' * (n_warn != 1)} | "
        f"0 LLM tokens ({report.ms:.1f} ms)"
    )
