"""Extract typed facts from Markdown memory and validate them. Pure, deterministic, no LLM."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .lexicon import Lexicon, seq

DEFAULT_RULES = Path(__file__).parent / "data" / "rules.yaml"

NAME_RE = r"(?-i:[A-Z][\w&'’-]*(?:\.\w[\w&'’-]*)*(?:\s+(?:of\s+|&\s+|de\s+)?[A-Z][\w&'’-]*(?:\.\w[\w&'’-]*)*)*)"
MACROS = {
    "NAME": rf"(?P<v>{NAME_RE})",
    "THING": r"(?P<v>[^.,;:()!?\n—–]+?)(?=\s*(?:[.,;:()!?\n—–]|\s-\s|\bsince\b|\bas of\b|$))",
}
DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
BULLET_RE = re.compile(r"^(\s*(?:[-*+]|\d+[.)])\s+)")
HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.*)$")
ARCHIVED_RE = re.compile(r"^\s*(?:(?:[-*+]|\d+[.)])\s+)?(?:\*\*)?(?:previously|formerly|archived)(?:\*\*)?\s*:", re.I)
STRUCK_RE = re.compile(r"~~.+?~~")
CLAUSE_SPLIT_RE = re.compile(r"[.;:,!?—–]|\bbut\b|\band\b|\bwhile\b|\bwhereas\b", re.I)
TOKEN_RE = re.compile(r"[a-z0-9]+")
# "CurrentEmployer: Acme", "MedicalAllergy(Priya): sesame", "[CurrentCity:: Pune]"
STRUCT_RE = re.compile(
    r"(?:^|\[)\s*(?P<p>[A-Z][A-Za-z]+)(?:\((?P<s>[^)]*)\))?\s*::?\s+(?P<v>[^\]\n]+?)\s*(?=\]|\(\d{4}-\d{2}-\d{2}\)|$)"
)
AUX = r"(?:is|was|has|had|also|now|recently|just|still|currently|really|always|never|got|gets|finally)"
USER = "user"
NON_PERSON = {"it", "this", "that", "which", "these", "those", "there", "everything", "something", "nothing",
              "code", "data", "logic", "file", "config", "module", "function", "service", "brief", "plan"}
NULL_VALUES = {"none", "nothing", "na", "n", "nil", "no", "unknown", "tbd"}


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
    subject: str = USER             # who the fact is about
    role: str | None = None         # for relation facts: "sister", "mom", …

    @property
    def where(self) -> str:
        return f"{self.file}:{self.line}"

    @property
    def subj(self) -> str:
        return self.subject.lower()

    def key(self) -> tuple[str, str, frozenset[str]]:
        return (self.subj, self.predicate, self.tokens)


@dataclass
class Violation:
    rule: str
    message: str
    facts: list[Fact]
    fix: str = ""
    severity: str = "error"

    def signature(self) -> tuple:
        """Position-independent identity, used to diff old vs new memory."""
        return (self.rule, tuple(sorted({(f.subj, f.predicate, tuple(sorted(f.tokens))) for f in self.facts})))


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
    relation: bool = False
    triggers: list[re.Pattern] = field(default_factory=list)


@dataclass
class Context:
    """What extraction knows beyond the current line."""

    people: set[str] = field(default_factory=set)         # names seen in relation facts
    aliases: dict[str, str] = field(default_factory=dict)  # role -> name ("sister" -> "Priya")
    heading_subject: str | None = None


def about(f: Fact) -> str:
    return "" if f.subj == USER else f" of {f.subject}"


# --------------------------------------------------------------------------- rules


@dataclass
class Rules:
    predicates: dict[str, Predicate]
    rules: list[dict]
    stopwords: frozenset[str]
    past_markers: list[str]
    user_words: frozenset[str] = frozenset({USER, "i", "me"})
    roles: list[str] = field(default_factory=list)
    not_names: frozenset[str] = frozenset()
    lexicon: Lexicon | None = None
    _past_re: re.Pattern = field(init=False)
    _subj_re: re.Pattern = field(init=False)

    def __post_init__(self) -> None:
        alts = "|".join(re.escape(m) for m in self.past_markers) or r"(?!x)x"
        self._past_re = re.compile(rf"(?:^|\W)(?:{alts})(?:\W|$)", re.I)
        roles = self._roles_alt()
        # The *shape* of a clause prefix that names a subject:
        #   "Priya ", "My sister ", "my sister Priya ", "Priya's husband ", "User's mom has "
        self._subj_re = re.compile(
            rf"^(?:(?:my|our|the user's|user's|their|his|her)\s+)?"
            rf"(?:(?P<role>{roles})\s*,?\s*)?"
            rf"(?P<name>(?-i:[A-Z][\w'’-]+(?:\s+[A-Z][\w'’-]+)?))?"
            rf"(?:(?:'s|’s)\s+(?P<role2>{roles}))?"
            rf"(?:\s+{AUX})*\s*$",
            re.I,
        )

    def _roles_alt(self) -> str:
        return "|".join(re.escape(r) for r in sorted(self.roles, key=len, reverse=True)) or r"(?!x)x"

    @classmethod
    def load(cls, path: str | Path | None = None) -> Rules:
        path = Path(path or DEFAULT_RULES).expanduser()
        raw = yaml.safe_load(path.read_text())
        subjects = raw.get("subjects") or {}
        roles = [r.lower() for r in subjects.get("roles") or []]
        role_alt = "|".join(re.escape(r) for r in sorted(roles, key=len, reverse=True)) or r"(?!x)x"
        macros = {**MACROS, "ROLE": role_alt}

        def compile_all(pats) -> list[re.Pattern]:
            out = []
            for p in pats or []:
                for k, v in macros.items():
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
                bool(spec.get("relation")),
                compile_all(spec.get("triggers")),
            )
            for name, spec in (raw.get("predicates") or {}).items()
        }
        rules = raw.get("rules") or []
        for r in rules:
            for p in r.get("predicates", []) + [r.get("protected")] + r.get("against", []):
                if p and p not in preds:
                    raise ValueError(f"rule {r.get('type')} references unknown predicate {p!r}")
        lex_names = raw.get("lexicons") or []
        lexicon = Lexicon.load(lex_names, raw.get("lexicon"), path.parent) if (lex_names or raw.get("lexicon")) else None
        return cls(
            preds,
            rules,
            frozenset(raw.get("stopwords") or []),
            list(raw.get("past_markers") or []),
            frozenset(w.lower() for w in subjects.get("user_words") or [USER, "i", "me"]),
            roles,
            frozenset(subjects.get("not_names") or []),
            lexicon,
        )

    # ------------------------------------------------------------------ tokens & subjects

    def tokens(self, value: str) -> frozenset[str]:
        return frozenset(t for t in seq(value) if t not in self.stopwords)

    def _clause_prefix(self, text: str, start: int) -> str:
        prefix = text[:start]
        cuts = [m.end() for m in CLAUSE_SPLIT_RE.finditer(prefix)]
        return prefix[cuts[-1] if cuts else 0 :]

    def _resolve(self, who: str, ctx: Context) -> str:
        w = who.strip()
        if w.lower() in self.user_words or w.lower() in ("the user", "user"):
            return USER
        return ctx.aliases.get(w.lower(), w)

    def subject_of(self, body: str, start: int, ctx: Context) -> str:
        default = ctx.heading_subject or USER
        prefix = self._clause_prefix(body, start).strip()
        if not prefix:
            return default
        m = self._subj_re.match(prefix)
        if not m:
            first = re.sub(r"['’]s$", "", prefix.split()[0].lower())
            return USER if first in self.user_words else default
        name, role, role2 = m.group("name"), m.group("role"), m.group("role2")
        if name and (name in self.not_names or name.split()[0] in self.not_names):
            name = None
        if name and name.lower() in self.user_words:
            name = None
            if not role and not role2:
                return USER
        if name and role2:
            return f"{name}'s {role2.lower()}"
        if role2 and not name:  # "User's mom"
            return self._resolve(role2.lower(), ctx)
        if name:
            return self._resolve(name, ctx)
        if role:
            return self._resolve(role.lower(), ctx)
        return default

    def heading_subject(self, heading: str, ctx: Context) -> str | None:
        """'## Priya', '## About Mom', '## Priya (sister)' -> that person; anything else -> user."""
        h = re.sub(r"(?i)^about\s+", "", heading.strip()).strip()
        for person in sorted(ctx.people, key=len, reverse=True):
            if re.search(rf"\b{re.escape(person)}\b", h):
                return person
        for role in sorted(self.roles, key=len, reverse=True):
            if re.fullmatch(rf"(?i)(?:my\s+)?{re.escape(role)}", h):
                return self._resolve(role, ctx)
        return None

    def _is_statement(self, body: str, m: re.Match, ctx: Context) -> bool:
        """Does this trigger word sit in a statement about a person, rather than a passing mention?
        'Lives in Pune' yes; 'eval logic lives in X', 'fields: allergies, seat_pref' no."""
        rest = body[m.end():].lstrip()
        if rest[:1] in (",", ";", "(", ")", "|", "`"):
            return False  # an item in a list / table / code mention
        if not rest and re.search(r"\b(?:in|at|to|of|by|for)$", m.group(0), re.I):
            return False  # dangling "lives in" at end of line
        return self._about_person(body, m.start(), ctx)

    def _about_person(self, body: str, start: int, ctx: Context) -> bool:
        """Is this clause about the user or a known person? ('Lives in Pune' yes; 'eval logic lives in X' no)"""
        prefix = self._clause_prefix(body, start).strip()
        if prefix and prefix.split()[0].lower() in NON_PERSON:
            return False
        if not prefix:
            return True
        m = self._subj_re.match(prefix)
        if not m:
            return re.sub(r"['’]s$", "", prefix.split()[0].lower()) in self.user_words
        name = m.group("name")
        if name and name.split()[0] not in self.not_names and name.lower() not in self.user_words:
            return name in ctx.people or name.lower() in ctx.aliases
        return True

    # ------------------------------------------------------------------ extraction

    def _is_past(self, text: str, start: int) -> bool:
        return bool(self._past_re.search(self._clause_prefix(text, start)))

    def extract_line(
        self, text: str, file: str = "MEMORY.md", line: int = 1, ctx: Context | None = None
    ) -> tuple[list[Fact], list[str]]:
        """-> (facts, predicates whose trigger words appear but nothing was extracted)"""
        ctx = ctx or Context()
        archived = bool(ARCHIVED_RE.match(text))
        date_m = DATE_RE.search(text)
        date = date_m.group(1) if date_m else None
        bm = BULLET_RE.match(text)
        offset = bm.end() if bm else 0
        body = text[offset:]
        struck = [(m.start(), m.end()) for m in STRUCK_RE.finditer(body)]
        facts: dict[tuple, Fact] = {}
        explicit: set[str] = set()
        nulls: set[str] = set()

        def add(pred: Predicate, value: str, m_start: int, m_end: int, past: bool, subject: str, role=None):
            value = value.strip(" '\"*`")
            words = value.split()
            while len(words) > 1 and words[0].lower() in self.stopwords:
                words.pop(0)  # "Has a peanut" -> "peanut"
            value = " ".join(words)
            toks = self.tokens(value)
            if not toks or toks <= NULL_VALUES | {"really", "known"}:
                nulls.add(pred.name)  # "Allergies: none" parsed fine, there's just nothing to store
                return
            f = Fact(pred.name, value, toks, file, line, text.strip(), date,
                     past or archived or any(a <= m_start < b for a, b in struck),
                     (m_start + offset, m_end + offset), subject, role)
            facts.setdefault(f.key(), f)

        # 1. explicit syntax
        for m in STRUCT_RE.finditer(body):
            pred = self.predicates.get(m.group("p"))
            if not pred:
                continue
            subject = self._resolve(m.group("s"), ctx) if m.group("s") else (ctx.heading_subject or USER)
            add(pred, m.group("v"), m.start(), m.end(), False, USER if pred.relation else subject)
            explicit.add(pred.name)

        # 2. phrasing patterns
        for pred in self.predicates.values():
            if pred.name in explicit:
                continue
            claimed: list[tuple[int, int]] = []  # spans already matched by a past_pattern
            for pats, is_past in ((pred.past_patterns, True), (pred.patterns, False)):
                for rx in pats:
                    for m in rx.finditer(body):
                        if not is_past and any(a < m.end() and m.start() < b for a, b in claimed):
                            continue
                        if is_past:
                            claimed.append(m.span())
                        role = m.groupdict().get("r")
                        if pred.relation:
                            subject = USER
                        else:
                            subject = self.subject_of(body, m.start(), ctx)
                        add(pred, m.group("v") or "", m.start(), m.end(),
                            is_past or self._is_past(body, m.start()), subject, role and role.lower())

        # 3. trigger words with nothing extracted -> flag instead of silently ignoring
        found = {f.predicate for f in facts.values()} | nulls
        unparsed = [
            p.name for p in self.predicates.values()
            if p.triggers and p.name not in found and not archived
            and any(self._is_statement(body, m, ctx) for t in p.triggers for m in t.finditer(body))
        ]
        return list(facts.values()), unparsed

    def _lines(self, docs: dict[str, str]):
        """Yield (file, line_no, raw, heading_text_or_None) for lintable lines."""
        for name, content in docs.items():
            in_front = in_code = False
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
                if in_code or not s:
                    continue
                h = HEADING_RE.match(raw)
                yield name, i, raw, (h.group(1) if h else None)

    def learn_people(self, docs: dict[str, str]) -> Context:
        ctx = Context()
        rel = [p for p in self.predicates.values() if p.relation]
        for _, _, raw, heading in self._lines(docs):
            src = heading if heading is not None else raw  # "## Rahul (cofounder)" declares a person too
            for pred in rel:
                for rx in pred.patterns:
                    for m in rx.finditer(src):
                        name = (m.group("v") or "").strip()
                        if heading is not None and not m.groupdict().get("r"):
                            continue  # in headings only "Name (role)"-style declarations count
                        if name:
                            ctx.people.add(name)
                            if m.groupdict().get("r"):
                                ctx.aliases.setdefault(m.group("r").lower(), name)
        return ctx

    def extract(self, docs: dict[str, str]) -> tuple[list[Fact], list[tuple[str, int, str, str]]]:
        """-> (facts, unparsed[(file, line, text, predicate)])"""
        ctx = self.learn_people(docs)
        facts: list[Fact] = []
        unparsed: list[tuple[str, int, str, str]] = []
        current_file = None
        for name, i, raw, heading in self._lines(docs):
            if name != current_file:
                current_file, ctx.heading_subject = name, None
            if heading is not None:
                ctx.heading_subject = self.heading_subject(heading, ctx)
                continue
            fs, missed = self.extract_line(raw, name, i, ctx)
            facts += fs
            unparsed += [(name, i, raw.strip(), p) for p in missed]
        return facts, unparsed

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
            by_subject: dict[str, list[Fact]] = {}
            for f in active:
                if f.predicate == pred.name:
                    by_subject.setdefault(f.subj, []).append(f)
            for fs in by_subject.values():
                groups = self._cluster(fs)
                if len(groups) > pred.max_count:
                    reps = sorted((newest(g) for g in groups), key=order_key)
                    out.append(
                        Violation(
                            "max-count",
                            f"Multiple active values for `{pred.name}`{about(reps[0])} (maxCount {pred.max_count})",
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
        for (_, pred, _), fs in by_key.items():
            if len({(f.file, f.line) for f in fs}) > 1:
                out.append(Violation("duplicate", f"`{pred}`{about(fs[0])} fact repeated", fs,
                                     "Delete the repeated lines", severity="warning"))
        return out

    def _check_disjoint(self, active: list[Fact], r: dict) -> list[Violation]:
        a, b = r["predicates"]
        out = []
        for fa in (f for f in active if f.predicate == a):
            for fb in (f for f in active if f.predicate == b and f.subj == fa.subj):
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

    def conflicts_with(self, protected: Fact, other: Fact, section: str | None) -> list[tuple[str, str]]:
        """(item, category) pairs in `other` that `protected` rules out."""
        lex = self.lexicon or Lexicon({})
        items = lex.rules_out(section, seq(protected.value)) if section else []
        known = {c for _, c in items} | set((lex.data.get(section) or {}) if section else {}) | set(lex.categories)
        known_words = {w for k in known for w in k.replace("_", " ").split()}
        # the protected value's own words count too ("kiwi allergy" vs "kiwi smoothie")
        items += [((t,), t) for t in protected.tokens if t not in known_words]
        return lex.hits(items, other.value)

    def _check_protected(self, active: list[Fact], r: dict) -> list[Violation]:
        out = []
        for p in (f for f in active if f.predicate == r["protected"]):
            for c in (f for f in active if f.predicate in r["against"] and f.subj == p.subj):
                hits = self.conflicts_with(p, c, r.get("lexicon"))
                if hits:
                    why = ", ".join(item if item == cat.replace("_", " ") else f"{item} → {cat.replace('_', ' ')}"
                                    for item, cat in hits)
                    out.append(
                        Violation(
                            "protected-fact",
                            f"`{c.predicate}`{about(c)} contradicts locked `{p.predicate}` ({why})",
                            [p, c],
                            "Protected facts change only with explicit human confirmation",
                        )
                    )
        return out

    def lint(self, docs: dict[str, str]) -> Report:
        t0 = time.perf_counter()
        facts, unparsed = self.extract(docs)
        violations = self.validate(facts)
        for file, line, text, pred in unparsed:
            stub = Fact(pred, "", frozenset(), file, line, text)
            violations.append(
                Violation("unparsed", f"Line mentions `{pred}` but no fact could be extracted", [stub],
                          f'Rephrase, or state it explicitly: "{pred}: <value>"', severity="warning")
            )
        return Report(facts, violations, (time.perf_counter() - t0) * 1000)

    def locked_facts(self, facts: list[Fact]) -> set[tuple]:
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
