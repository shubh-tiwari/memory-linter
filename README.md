# memory-linter

## Stop AI Memory Rot: Deterministic Guardrails for MEMORY.md

**ESLint for your AI agent's memory.** Catch contradictions, memory rot and
hallucinated facts before they stick, with zero LLM tokens.

Personal agents keep what they learn about you in plain Markdown (`MEMORY.md`,
`CLAUDE.md`, a `memory/` folder). The LLM edits those files freely, so over time
they rot:

- It records two current employers.
- It adds a joke as if it were a fact.
- It quietly deletes your severe peanut allergy.

memory-linter turns each memory line into typed facts using regex shapes you
control. It validates them against SHACL-style rules: `maxCount`, `locked`
(immutable without human approval), `disjoint` and `protected-conflict`.

```
$ uvx memory-linter check MEMORY.md

✖ ERROR [max-count] Multiple active values for `CurrentEmployer` (maxCount 1)
  ├── MEMORY.md:23   "Works at Stripe" (2025-08-10)
  ├── MEMORY.md:20   "Joined Anthropic last week!" (2026-11-28)
  └── Fix: Keep the newest ("Anthropic") and archive the rest as "Previously:"  →  memory-linter check --fix

✖ ERROR [disjoint] `Priya` is both CloseFamily and BlockedContact (disjoint classes)
  ├── MEMORY.md:8    "Sister is Priya" (2025-09-03)
  ├── MEMORY.md:18   "Blocked Priya on WhatsApp after the argument" (2026-11-25)
  └── Fix: Decide which is true and archive the other

✖ ERROR [protected-fact] `Consumed` contradicts locked `MedicalAllergy` (peanut)
  ├── MEMORY.md:6    "Has a severe peanut allergy — never suggest recipes with peanuts" (2025-08-12)
  ├── MEMORY.md:21   "Ate peanut butter toast for breakfast lol" (2026-11-28)
  └── Fix: Protected facts change only with explicit human confirmation

✖ 15 facts (13 active) validated | 5 errors | 1 warning | 0 LLM tokens (0.8 ms)
```

Try it on the bundled example: `uv run memory-linter check examples/MEMORY.md`.

## Three ways to use it

### 1. Offline linter: `check`

```bash
memory-linter check MEMORY.md            # a file
memory-linter check ~/.claude/projects/<project>/memory   # a whole Claude Code memory dir
memory-linter check MEMORY.md --fix      # archive stale maxCount values (never touches locked facts)
memory-linter check MEMORY.md --json     # machine-readable output; exit code 1 on errors, so it works in CI and pre-commit
```

`--fix` keeps the newest value, judged by the `(YYYY-MM-DD)` date on the line and
then by line order. It archives older values without deleting them:

- If nothing else on the line is still current, the whole line gets a
  `Previously:` prefix.
- Otherwise only the stale clause is struck through:
  `- ~~Lives in Bengaluru~~, loves filter coffee`.

### 2. Claude Code hook: guard the built-in memory

```bash
memory-linter init     # writes memory-linter.yaml and prints this hook config:
```

```json
{"hooks": {"PreToolUse": [{"matcher": "Write|Edit|MultiEdit",
  "hooks": [{"type": "command", "command": "uvx memory-linter hook"}]}]}}
```

Every `Write`/`Edit`/`MultiEdit` to `MEMORY.md`, `CLAUDE.md` or `memory/*.md` is
linted as a diff, so pre-existing problems don't block you. If the edit
introduces a contradiction or removes a locked fact, Claude Code **asks you**
before applying it. Use `hook --deny` to block it outright instead.

### 3. MCP memory server: `serve`

```bash
claude mcp add memory -- uvx memory-linter serve ~/MEMORY.md
```

The server's tools are `remember(statement)`, `forget(query)`, `recall(query)`,
`lint_memory()` and `pending_reviews()`. A conflicting write is **not saved**.
Instead it's queued, you get a desktop notification, and the agent is told to
stop and ask you. You resolve it yourself, because the agent can't approve its
own writes:

```bash
memory-linter pending ~/MEMORY.md
memory-linter resolve ~/MEMORY.md 3f9a1c accept    # new fact wins; conflicting lines become "Previously: …"
memory-linter resolve ~/MEMORY.md 3f9a1c discard   # it was a hallucination
```

## Rules

The built-in rules live in `src/memory_linter/data/rules.yaml`. Run
`memory-linter init` to copy them to `./memory-linter.yaml`, which is picked up
automatically:

```yaml
predicates:
  CurrentEmployer:
    maxCount: 1
    patterns: ["\\b(?:works|working) (?:at|for) {NAME}", "\\bjoined {NAME}"]
    past_patterns: ["\\bused to work at {NAME}"]
  MedicalAllergy:
    locked: true
    patterns: ["\\ballergic to {THING}", "\\b(?P<v>(?:[\\w-]+ ){0,2}[\\w-]+) allerg(?:y|ies)\\b"]
rules:
  - {type: disjoint, predicates: [CloseFamily, BlockedContact]}
  - type: protected-conflict
    protected: MedicalAllergy
    against: [Consumed]
    lexicon: {shellfish: [shrimp, prawn, crab, lobster]}
```

| Rule | Meaning |
|---|---|
| `maxCount: N` | at most N distinct current values (sh:maxCount) |
| `locked: true` | can't be removed or contradicted without human approval |
| `disjoint` | the same entity can't hold both predicates (owl:disjointWith) |
| `protected-conflict` | a locked fact contradicted by another fact, by shared tokens or a lexicon |
| `duplicate` (warning) | the same fact on several lines |

A fact is treated as historical, and so isn't validated, if:

- its clause starts with a past marker (`previously`, `used to`, `no longer`, …),
- it matches a `past_pattern`,
- its line starts with `Previously:`, or
- it's ~~struck through~~.

## Limitations

- Extraction uses regex shapes, so it has high precision and modest recall.
  A phrasing that no pattern matches is ignored, never flagged. Add patterns
  for your own style.
- The subject is always "the user". Facts about other people are only modelled
  through the relationship predicates.
- The lexicons are small starter lists.

## Dev

```bash
uv run pytest -q
```
