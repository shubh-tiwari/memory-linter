"""Diff-based gate: what does a proposed memory write break that wasn't already broken?"""

from __future__ import annotations

from dataclasses import dataclass, field

from .core import Fact, Rules, Violation


@dataclass
class GateResult:
    introduced: list[Violation] = field(default_factory=list)
    removed_locked: list[Fact] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.introduced and not self.removed_locked

    def reasons(self) -> list[str]:
        out = [f"[{v.rule}] {v.message}: " + " vs ".join(f'"{f.text}"' for f in v.facts) for v in self.introduced]
        out += [f'[locked] removes protected `{f.predicate}` fact: "{f.text}"' for f in self.removed_locked]
        return out


def gate(rules: Rules, old_docs: dict[str, str], new_docs: dict[str, str]) -> GateResult:
    old, new = rules.lint(old_docs), rules.lint(new_docs)
    before = {v.signature() for v in old.errors}
    result = GateResult(introduced=[v for v in new.errors if v.signature() not in before])
    still_locked = rules.locked_facts(new.facts)
    seen = set()
    for f in old.facts:
        k = f.key()
        if not f.past and rules.predicates[f.predicate].locked and k not in still_locked and k not in seen:
            seen.add(k)
            result.removed_locked.append(f)
    return result
