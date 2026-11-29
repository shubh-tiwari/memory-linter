"""Edits to the Markdown memory file, and the human-approval queue."""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path

from .core import Fact, Report, Rules, archive_line, newest


# --------------------------------------------------------------------------- line edits


def strike(line: str, facts: list[Fact], active_on_line: list[Fact]) -> str:
    """Archive `facts` on this line: whole-line 'Previously:' if nothing else live is
    on it, otherwise ~~strike~~ just the stale clauses."""
    if {f.key() for f in active_on_line} <= {f.key() for f in facts}:
        return archive_line(line)
    for f in sorted(facts, key=lambda f: f.span[0], reverse=True):
        a, b = f.span
        if a < b and "~~" not in line[a:b]:
            line = f"{line[:a]}~~{line[a:b]}~~{line[b:]}"
    return line


def archive_facts(lines: list[str], to_archive: list[Fact], all_facts: list[Fact], file: str) -> list[int]:
    """Mutates `lines` in place; returns 1-based line numbers changed."""
    changed = []
    by_line: dict[int, list[Fact]] = {}
    for f in to_archive:
        if f.file == file:
            by_line.setdefault(f.line, []).append(f)
    for ln, fs in by_line.items():
        live = [f for f in all_facts if f.file == file and f.line == ln and not f.past]
        new = strike(lines[ln - 1], fs, live)
        if new != lines[ln - 1]:
            lines[ln - 1] = new
            changed.append(ln)
    return sorted(changed)


def autofix(rules: Rules, target: Path, report: Report) -> dict[str, list[int]]:
    """--fix: for maxCount conflicts on unlocked predicates, keep the newest value, archive the rest.
    `target` is the file or directory that was linted. Returns {file: changed line numbers}."""
    to_archive: list[Fact] = []
    for v in report.violations:
        if v.rule != "max-count" or rules.predicates[v.facts[0].predicate].locked:
            continue
        keep = newest(v.facts)
        pred = keep.predicate
        to_archive += [
            f for f in report.facts
            if f.predicate == pred and f.subj == keep.subj and not f.past
            and not (f.tokens <= keep.tokens or keep.tokens <= f.tokens)
        ]
    out: dict[str, list[int]] = {}
    for file in sorted({f.file for f in to_archive}):
        path = target / file if target.is_dir() else target
        lines = path.read_text().splitlines()
        changed = archive_facts(lines, to_archive, report.facts, file)
        if changed:
            path.write_text("\n".join(lines) + "\n")
            out[file] = changed
    return out


def append_line(path: Path, statement: str, when: str | None = None) -> str:
    when = when or date.today().isoformat()
    line = f"- {statement.strip().rstrip('.')} ({when})"
    text = path.read_text() if path.exists() else "# Memory\n"
    path.write_text(text.rstrip("\n") + "\n" + line + "\n")
    return line


def replace_lines(path: Path, mapping: dict[str, str | None]) -> int:
    """Replace (or delete, when value is None) lines matching exact stripped text."""
    lines, n = [], 0
    for ln in path.read_text().splitlines():
        if ln.strip() in mapping:
            n += 1
            if mapping[ln.strip()] is not None:
                lines.append(mapping[ln.strip()])
            continue
        lines.append(ln)
    path.write_text("\n".join(lines) + "\n")
    return n


# --------------------------------------------------------------------------- pending queue


@dataclass
class Pending:
    id: str
    kind: str                  # "remember" | "forget"
    statement: str             # new line (remember) or the query (forget)
    reasons: list[str]
    conflicting_lines: list[str]   # existing lines to archive (remember) / delete (forget)
    created: float = field(default_factory=time.time)


class PendingQueue:
    def __init__(self, memory_file: Path):
        self.path = memory_file.parent / ".memory-linter" / f"{memory_file.name}.pending.json"

    def load(self) -> list[Pending]:
        if not self.path.exists():
            return []
        return [Pending(**p) for p in json.loads(self.path.read_text())]

    def save(self, items: list[Pending]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps([asdict(p) for p in items], indent=2))

    def add(self, kind: str, statement: str, reasons: list[str], conflicting: list[str]) -> Pending:
        p = Pending(uuid.uuid4().hex[:6], kind, statement, reasons, conflicting)
        self.save(self.load() + [p])
        return p

    def pop(self, pid: str) -> Pending:
        items = self.load()
        match = [p for p in items if p.id == pid]
        if not match:
            raise KeyError(pid)
        self.save([p for p in items if p.id != pid])
        return match[0]


def apply_pending(path: Path, p: Pending) -> str:
    if p.kind == "remember":
        n = replace_lines(path, {line: archive_line(line) for line in p.conflicting_lines})
        added = append_line(path, p.statement)
        return f"archived {n} conflicting line(s), added: {added}"
    n = replace_lines(path, {line: None for line in p.conflicting_lines})
    return f"removed {n} line(s)"
