"""Extract typed facts from Markdown memory and validate them. Pure, deterministic, no LLM."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_RULES = Path(__file__).parent / "data" / "rules.yaml"

MACROS = {
    "NAME": r"(?P<v>(?-i:[A-Z][\w&'’-]*(?:\.\w[\w&'’-]*)*(?:\s+(?:of\s+|&\s+|de\s+)?[A-Z][\w&'’-]*(?:\.\w[\w&'’-]*)*)*))",
    "THING": r"(?P<v>[^.,;:()!?\n—–]+?)(?=\s*(?:[.,;:()!?\n—–]|\s-\s|\bsince\b|\bas of\b|$))",
}
DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
BULLET_RE = re.compile(r"^(\s*(?:[-*+]|\d+[.)])\s+)")
ARCHIVED_RE = re.compile(r"^\s*(?:(?:[-*+]|\d+[.)])\s+)?(?:\*\*)?(?:previously|formerly|archived)(?:\*\*)?\s*:", re.I)
STRUCK_RE = re.compile(r"~~.+?~~")
CLAUSE_SPLIT_RE = re.compile(r"[.;,!?—–]|\bbut\b|\band\b", re.I)
TOKEN_RE = re.compile(r"[a-z0-9]+")


# --------------------------------------------------------------------------- model


@dataclass(frozen=True)
class Fact:
    predicate: str
    value: str
    tokens: frozenset[str]
    file: str
    line: int
    text: str
    date: str | None = None
    past: bool = False
    span: tuple[int, int] = (0, 0)  # character span of the matched clause within the raw line

    @property
    def where(self) -> str:
        return f"{self.file}:{self.line}"

    def key(self) -> tuple[str, frozenset[str]]:
        return (self.predicate, self.tokens)


@dataclass
class Violation:
    rule: str
    message: str
    facts: list[Fact]
    fix: str = ""
    severity: str = "error"

    def signature(self) -> tuple:
        """Position-independent identity, used to diff old vs new memory."""
        return (self.rule, tuple(sorted({(f.predicate, tuple(sorted(f.tokens))) for f in self.facts})))


@dataclass
class Report:
    facts: list[Fact]
    violations: list[Violation]
    ms: float = 0.0

    @property
    def errors(self) -> list[Violation]:
        return [v for v in self.violations if v.severity == "error"]

    @property
    def warnings(self) -> list[Violation]:
        return [v for v in self.violations if v.severity != "error"]


@dataclass
class Predicate:
    name: str
    patterns: list[re.Pattern]
    past_patterns: list[re.Pattern]
    max_count: int | None = None
    locked: bool = False


@dataclass
class Rules:
    predicates: dict[str, Predicate]
    rules: list[dict]
    stopwords: frozenset[str]
    past_markers: list[str]
    _past_re: re.Pattern = field(init=False)

    def __post_init__(self) -> None:
        alts = "|".join(re.escape(m) for m in self.past_markers) or r"(?!x)x"
        self._past_re = re.compile(rf"(?:^|\W)(?:{alts})(?:\W|$)", re.I)

    @classmethod
    def load(cls, path: str | Path | None = None) -> Rules:
        raw = yaml.safe_load(Path(path or DEFAULT_RULES).expanduser().read_text())

        def compile_all(pats) -> list[re.Pattern]:
            out = []
            for p in pats or []:
                for k, v in MACROS.items():
                    p = p.replace("{" + k + "}", v)
                out.append(re.compile(p, re.I))
            return out

        preds = {
            name: Predicate(
                name,
                compile_all(spec.get("patterns")),
                compile_all(spec.get("past_patterns")),
                spec.get("maxCount"),
                bool(spec.get("locked")),
            )
            for name, spec in (raw.get("predicates") or {}).items()
        }
        rules = raw.get("rules") or []
        for r in rules:
            for p in r.get("predicates", []) + [r.get("protected")] + r.get("against", []):
                if p and p not in preds:
                    raise ValueError(f"rule {r.get('type')} references unknown predicate {p!r}")
        return cls(preds, rules, frozenset(raw.get("stopwords") or []), list(raw.get("past_markers") or []))

    # ------------------------------------------------------------------ extraction

    def tokens(self, value: str) -> frozenset[str]:
        out = set()
        for t in TOKEN_RE.findall(value.lower()):
            if t in self.stopwords:
                continue
            if len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
                t = t[:-1]  # peanuts -> peanut
            out.add(t)
        return frozenset(out)

    def _clause_is_past(self, text: str, start: int) -> bool:
        prefix = text[:start]
        cuts = [m.end() for m in CLAUSE_SPLIT_RE.finditer(prefix)]
        clause = prefix[cuts[-1] if cuts else 0 :]
        return bool(self._past_re.search(clause))

    def extract_line(self, text: str, file: str = "MEMORY.md", line: int = 1) -> list[Fact]:
        archived = bool(ARCHIVED_RE.match(text))
        date_m = DATE_RE.search(text)
        bm = BULLET_RE.match(text)
        offset = bm.end() if bm else 0
        body = text[offset:]
        struck = [(m.start(), m.end()) for m in STRUCK_RE.finditer(body)]
        facts: dict[tuple, Fact] = {}
        for pred in self.predicates.values():
            claimed: list[tuple[int, int]] = []  # spans already matched by a past_pattern
            for pats, is_past in ((pred.past_patterns, True), (pred.patterns, False)):
                for rx in pats:
                    for m in rx.finditer(body):
                        if not is_past and any(a < m.end() and m.start() < b for a, b in claimed):
                            continue
                        if is_past:
                            claimed.append(m.span())
                        value = m.group("v").strip(" '\"*`")
                        toks = self.tokens(value)
                        k = (pred.name, toks)
                        if not toks or k in facts:
                            continue
                        past = (
                            archived
                            or is_past
                            or self._clause_is_past(body, m.start())
                            or any(a <= m.start() < b for a, b in struck)
                        )
                        date = date_m.group(1) if date_m else None
                        span = (m.start() + offset, m.end() + offset)
                        facts[k] = Fact(pred.name, value, toks, file, line, text.strip(), date, past, span)
        return list(facts.values())

    def extract(self, docs: dict[str, str]) -> list[Fact]:
        facts: list[Fact] = []
        for name, content in docs.items():
            in_front = False
            in_code = False
            for i, raw in enumerate(content.splitlines(), 1):
                s = raw.strip()
                if i == 1 and s == "---":
                    in_front = True
                    continue
                if in_front:
                    in_front = s != "---"
                    continue
                if s.startswith("```"):
                    in_code = not in_code
                    continue
                if in_code or not s or s.startswith("#"):
                    continue
                facts += self.extract_line(raw, name, i)
        return facts

    # ------------------------------------------------------------------ validation

    def validate(self, facts: list[Fact]) -> list[Violation]:
        active = [f for f in facts if not f.past]
        out: list[Violation] = []
        out += self._check_cardinality(active)
        out += self._check_duplicates(active)
        for r in self.rules:
            if r["type"] == "disjoint":
                out += self._check_disjoint(active, r)
            elif r["type"] == "protected-conflict":
                out += self._check_protected(active, r)
        return out

    @staticmethod
    def _cluster(facts: list[Fact]) -> list[list[Fact]]:
        """Group facts whose values are the same entity (token-set equal or subset)."""
        groups: list[list[Fact]] = []
        for f in facts:
            for g in groups:
                t = g[0].tokens
                if f.tokens <= t or t <= f.tokens:
                    g.append(f)
                    break
            else:
                groups.append([f])
        return groups

    def _check_cardinality(self, active: list[Fact]) -> list[Violation]:
        out = []
        for pred in self.predicates.values():
            if not pred.max_count:
                continue
            groups = self._cluster([f for f in active if f.predicate == pred.name])
            if len(groups) > pred.max_count:
                reps = sorted((newest(g) for g in groups), key=order_key)
                out.append(
                    Violation(
                        "max-count",
                        f"Multiple active values for `{pred.name}` (maxCount {pred.max_count})",
                        reps,
                        f'Keep the newest ("{reps[-1].value}") and archive the rest as "Previously:"'
                        + ("" if pred.locked else "  →  memory-linter check --fix"),
                    )
                )
        return out

    def _check_duplicates(self, active: list[Fact]) -> list[Violation]:
        out = []
        by_key: dict[tuple, list[Fact]] = {}
        for f in active:
            by_key.setdefault(f.key(), []).append(f)
        for (pred, _), fs in by_key.items():
            lines = {(f.file, f.line) for f in fs}
            if len(lines) > 1:
                out.append(
                    Violation("duplicate", f"`{pred}` fact repeated", fs, "Delete the repeated lines", severity="warning")
                )
        return out

    def _check_disjoint(self, active: list[Fact], r: dict) -> list[Violation]:
        a, b = r["predicates"]
        out = []
        for fa in (f for f in active if f.predicate == a):
            for fb in (f for f in active if f.predicate == b):
                if fa.tokens <= fb.tokens or fb.tokens <= fa.tokens:
                    out.append(
                        Violation(
                            "disjoint",
                            f"`{fa.value}` is both {a} and {b} (disjoint classes)",
                            sorted([fa, fb], key=order_key),
                            "Decide which is true and archive the other",
                        )
                    )
        return out

    def _check_protected(self, active: list[Fact], r: dict) -> list[Violation]:
        lex = {k.lower(): set(v) for k, v in (r.get("lexicon") or {}).items()}
        out = []
        for p in (f for f in active if f.predicate == r["protected"]):
            triggers = set(p.tokens)
            for key in p.tokens:
                triggers |= lex.get(key, set())
            for c in (f for f in active if f.predicate in r["against"]):
                hit = triggers & c.tokens
                if hit:
                    out.append(
                        Violation(
                            "protected-fact",
                            f"`{c.predicate}` contradicts locked `{p.predicate}` ({', '.join(sorted(hit))})",
                            [p, c],
                            "Protected facts change only with explicit human confirmation",
                        )
                    )
        return out

    def lint(self, docs: dict[str, str]) -> Report:
        import time

        t0 = time.perf_counter()
        facts = self.extract(docs)
        violations = self.validate(facts)
        return Report(facts, violations, (time.perf_counter() - t0) * 1000)

    def locked_facts(self, facts: list[Fact]) -> set[tuple[str, frozenset[str]]]:
        return {f.key() for f in facts if not f.past and self.predicates[f.predicate].locked}


def order_key(f: Fact) -> tuple:
    return (f.date or "0000-00-00", f.file, f.line)


def newest(facts: list[Fact]) -> Fact:
    return max(facts, key=order_key)


# --------------------------------------------------------------------------- io


def load_docs(target: str | Path) -> dict[str, str]:
    """A file, or every *.md in a directory (e.g. a Claude Code memory dir)."""
    p = Path(target).expanduser()
    if p.is_dir():
        return {str(f.relative_to(p)): f.read_text() for f in sorted(p.rglob("*.md"))}
    return {p.name: p.read_text()}


def archive_line(line: str) -> str:
    """'- Works at Stripe' -> '- Previously: Works at Stripe'"""
    if ARCHIVED_RE.match(line):
        return line
    m = BULLET_RE.match(line)
    head = m.group(1) if m else ""
    return f"{head}Previously: {line[len(head):].lstrip()}"
