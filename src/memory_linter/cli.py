from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from .core import DEFAULT_RULES, Rules, load_docs

RULES_NAME = "memory-linter.yaml"


def find_rules(explicit: str | None, target: Path | None = None) -> Rules:
    """--rules, else memory-linter.yaml next to the target / in cwd, else built-in defaults."""
    if explicit:
        return Rules.load(explicit)
    for d in filter(None, [target and (target if target.is_dir() else target.parent), Path.cwd()]):
        if (d / RULES_NAME).exists():
            return Rules.load(d / RULES_NAME)
    return Rules.load(DEFAULT_RULES)


def cmd_check(a) -> int:
    from .report import print_report
    from .store import autofix

    target = Path(a.target).expanduser()
    if not target.exists():
        print(f"no such file or directory: {target}", file=sys.stderr)
        return 2
    rules = find_rules(a.rules, target)
    report = rules.lint(load_docs(target))
    if a.fix:
        changed = autofix(rules, target, report)
        for file, lines in changed.items():
            print(f"fixed {file}: archived stale values on line(s) {', '.join(map(str, lines))}")
        if changed:
            report = rules.lint(load_docs(target))
            print()
    if a.json:
        print(json.dumps({
            "facts": [vars(f) | {"tokens": sorted(f.tokens)} for f in report.facts],
            "violations": [
                {"rule": v.rule, "severity": v.severity, "message": v.message, "fix": v.fix,
                 "facts": [f.where for f in v.facts]}
                for v in report.violations
            ],
            "ms": report.ms,
        }, indent=2, default=list))
    else:
        print_report(report, quiet_warnings=a.quiet)
    failing = report.errors + (report.warnings if a.strict else [])
    return 1 if failing else 0


def cmd_serve(a) -> int:
    from .server import build_server

    path = Path(a.file).expanduser()
    build_server(path, find_rules(a.rules, path), notify_on_reject=not a.no_notify).run()
    return 0


def cmd_hook(a) -> int:
    from .hook import run

    return run(find_rules(a.rules), a.glob or None, deny=a.deny)


def cmd_pending(a) -> int:
    from .store import PendingQueue

    items = PendingQueue(Path(a.file).expanduser().resolve()).load()
    if not items:
        print("No pending reviews.")
    for p in items:
        print(f"#{p.id}  {p.kind}: {p.statement}")
        for r in p.reasons:
            print(f"    ✖ {r}")
        verb = "archive" if p.kind == "remember" else "delete"
        for line in p.conflicting_lines:
            print(f"    accept will {verb}: {line}")
    return 0


def cmd_resolve(a) -> int:
    from .store import PendingQueue, apply_pending

    path = Path(a.file).expanduser().resolve()
    try:
        p = PendingQueue(path).pop(a.id)
    except KeyError:
        print(f"no pending review #{a.id}", file=sys.stderr)
        return 1
    if a.decision == "discard":
        print(f"discarded #{p.id}: {p.statement}")
    else:
        print(f"accepted #{p.id}: {apply_pending(path, p)}")
    return 0


def cmd_explain(a) -> int:
    """Show how lines are parsed: subject, predicate, value, and anything flagged."""
    rules = find_rules(a.rules)
    text = "\n".join(f"- {s}" for s in a.text)
    report = rules.lint({"input": text})
    for f in report.facts:
        state = " (past)" if f.past else ""
        print(f"{f.line:>2}  {f.subject:<12} {f.predicate:<20} {f.value!r}{state}")
    for v in report.violations:
        print(f"    {'✖' if v.severity == 'error' else '⚠'} [{v.rule}] {v.message}")
    if not report.facts and not report.violations:
        print("no facts recognised")
    return 0


def cmd_init(a) -> int:
    dest = Path(a.dir) / RULES_NAME
    if dest.exists():
        print(f"{dest} already exists")
    else:
        shutil.copy(DEFAULT_RULES, dest)
        print(f"wrote {dest}")
    hook = {
        "hooks": {
            "PreToolUse": [{
                "matcher": "Write|Edit|MultiEdit",
                "hooks": [{"type": "command", "command": "uvx memory-linter hook"}],
            }]
        }
    }
    print("\nTo guard Claude Code's own memory writes, merge this into ~/.claude/settings.json:\n")
    print(json.dumps(hook, indent=2))
    return 0


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser("memory-linter", description="ESLint for your AI agent's MEMORY.md")
    ap.add_argument("--rules", help=f"rules file (default: ./{RULES_NAME} or built-in)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check", help="lint a memory file or directory")
    c.add_argument("target", nargs="?", default="MEMORY.md")
    c.add_argument("--fix", action="store_true", help="archive stale values for maxCount conflicts")
    c.add_argument("--json", action="store_true")
    c.add_argument("--strict", action="store_true", help="exit 1 on warnings too")
    c.add_argument("-q", "--quiet", action="store_true", help="hide warnings")
    c.set_defaults(fn=cmd_check)

    s = sub.add_parser("serve", help="run the guarded MCP memory server (stdio)")
    s.add_argument("file", nargs="?", default="MEMORY.md")
    s.add_argument("--no-notify", action="store_true")
    s.set_defaults(fn=cmd_serve)

    h = sub.add_parser("hook", help="Claude Code PreToolUse hook (reads event JSON on stdin)")
    h.add_argument("--deny", action="store_true", help="deny instead of asking the user")
    h.add_argument("--glob", action="append", help="memory file glob (repeatable)")
    h.set_defaults(fn=cmd_hook)

    p = sub.add_parser("pending", help="list writes awaiting approval")
    p.add_argument("file", nargs="?", default="MEMORY.md")
    p.set_defaults(fn=cmd_pending)

    r = sub.add_parser("resolve", help="approve or discard a pending write")
    r.add_argument("file")
    r.add_argument("id")
    r.add_argument("decision", choices=["accept", "discard"])
    r.set_defaults(fn=cmd_resolve)

    e = sub.add_parser("explain", help="show how sentences are parsed (debug your rules)")
    e.add_argument("text", nargs="+", help="one or more memory lines")
    e.set_defaults(fn=cmd_explain)

    i = sub.add_parser("init", help=f"write {RULES_NAME} and print the Claude Code hook config")
    i.add_argument("dir", nargs="?", default=".")
    i.set_defaults(fn=cmd_init)

    a = ap.parse_args(argv)
    sys.exit(a.fn(a))


if __name__ == "__main__":
    main()
