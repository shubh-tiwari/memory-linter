"""Category lexicons (food/allergens/diets, or your own) with nesting and exceptions."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

BUILTIN_DIR = Path(__file__).parent / "data" / "lexicons"
WORD_RE = re.compile(r"[a-z0-9]+")


def norm(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"  # anchovies -> anchovy
    if word.endswith(("ches", "shes", "xes", "sses")):
        return word[:-2]  # sandwiches -> sandwich, glasses -> glass
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]  # peanuts -> peanut, cheeses -> cheese
    return word


def seq(text: str) -> tuple[str, ...]:
    return tuple(norm(w) for w in WORD_RE.findall(text.lower().replace("-", " ")))


def find_all(phrase: tuple[str, ...], tokens: tuple[str, ...]) -> list[int]:
    n = len(phrase)
    return [i for i in range(len(tokens) - n + 1) if tokens[i : i + n] == phrase] if n else []


def find(phrase: tuple[str, ...], tokens: tuple[str, ...]) -> int:
    hits = find_all(phrase, tokens)
    return hits[0] if hits else -1


def _merge(base: dict, extra: dict) -> dict:
    for section, entries in (extra or {}).items():
        dest = base.setdefault(section, {})
        for k, v in (entries or {}).items():
            dest[k] = list(dict.fromkeys(list(dest.get(k, [])) + list(v or [])))
    return base


class Lexicon:
    def __init__(self, data: dict):
        self.data = data
        self.categories: dict[str, list[str]] = data.get("categories", {})
        self.exceptions = {c: [seq(p) for p in ps] for c, ps in (data.get("exceptions") or {}).items()}
        self.exempt_if = {c: [seq(p) for p in ps] for c, ps in (data.get("exempt_if") or {}).items()}
        self._cache: dict[str, list[tuple[tuple[str, ...], str]]] = {}

    @classmethod
    def load(cls, names: list[str], extra: dict | None = None, base_dir: Path | None = None) -> Lexicon:
        data: dict = {}
        for name in names:
            p = BUILTIN_DIR / f"{name}.yaml"
            if not p.exists():
                p = (base_dir or Path.cwd()) / name
            _merge(data, yaml.safe_load(p.read_text()))
        return cls(_merge(data, extra or {}))

    def expand(self, items: list[str], category: str, seen: frozenset[str] = frozenset()) -> list[tuple[tuple[str, ...], str]]:
        """-> [(phrase tokens, category it came from)]"""
        out = []
        for item in items:
            if item.startswith("@"):
                name = item[1:]
                if name in seen:
                    continue
                if name not in self.categories:
                    raise ValueError(f"lexicon references unknown category @{name}")
                out += self.expand(self.categories[name], name, seen | {name})
            else:
                out.append((seq(item), category))
        return out

    def rules_out(self, section: str, value_tokens: tuple[str, ...]) -> list[tuple[tuple[str, ...], str]]:
        """Everything a protected value (e.g. 'severe tree nut', 'vegan') rules out."""
        found: list[tuple[tuple[str, ...], str]] = []
        entries = dict(self.data.get(section) or {})
        for cat in self.categories:  # 'tree_nut' category is addressable as 'tree nut'
            entries.setdefault(cat.replace("_", " "), [f"@{cat}"])
        for key, items in entries.items():
            k = seq(key)
            if k and find(k, value_tokens) >= 0:
                found += self.expand(items, key.replace(" ", "_"))
        return found

    def _negated(self, tokens: tuple[str, ...]) -> set[str]:
        """Categories explicitly excluded by the text: 'gluten-free', 'dairy free', 'without egg', 'eggless'."""
        words: list[str] = []
        for i, w in enumerate(tokens):
            if w in ("free", "less") and i:
                words.append(tokens[i - 1])
            elif w in ("without", "no", "zero", "skip", "skipped", "minus") and i + 1 < len(tokens):
                words.append(tokens[i + 1])
            elif w.endswith("less") and len(w) > 5:
                words.append(w[:-4])  # eggless, meatless
        cats: set[str] = set()
        for w in words:
            cats |= {c for _, c in self.rules_out("allergies", (w,))}
            cats |= {c for _, c in self.rules_out("diets", (w,))}
        return cats

    def hits(self, rules_out: list[tuple[tuple[str, ...], str]], text: str) -> list[tuple[str, str]]:
        """Which ruled-out items occur in `text`, as (item, category). Respects span exceptions
        ('peanut butter' is not dairy), whole-text substitutes ('oat milk latte') and negation
        ('gluten-free bread'). Keeps the longest matching item per category."""
        tokens = seq(text)
        negated = self._negated(tokens)
        best: dict[str, str] = {}
        for phrase, cat in rules_out:
            if cat in negated or any(find(e, tokens) >= 0 for e in self.exempt_if.get(cat, [])):
                continue
            masks = [(j, j + len(e)) for e in self.exceptions.get(cat, []) for j in find_all(e, tokens)]
            if any(not any(a <= i < b for a, b in masks) for i in find_all(phrase, tokens)):
                item = " ".join(phrase)
                if len(item) > len(best.get(cat, "")):
                    best[cat] = item
        return [(item, cat) for cat, item in best.items()]
