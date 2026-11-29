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

The server's tools are `remember(statement, predicate?, subject?)`, `forget(query)`,
`recall(query)`, `lint_memory()` and `pending_reviews()`. If a plain sentence
looks like a typed fact but doesn't parse, `remember` refuses it and asks the
agent to resend it with an explicit `predicate` (and `subject`), so ambiguous
facts never get stored untyped. A conflicting write is **not saved**.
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
| `unparsed` (warning) | a line about a person uses a trigger word (`allergic`, `works at`, `lives in`, …) but no fact could be extracted |

A fact is treated as historical, and so isn't validated, if:

- its clause starts with a past marker (`previously`, `used to`, `no longer`, …),
- it matches a `past_pattern`,
- its line starts with `Previously:`, or
- it's ~~struck through~~.

## How facts are recognised

**Phrasing patterns.** Each predicate has regex shapes for the usual ways of
saying it: "Works at X", "Backend engineer at X", "Got an offer from X", "Based
out of X", "Can't eat X", "Doesn't eat pork", "Is lactose intolerant", and so on.

**Nothing slips through silently.** Each predicate also has trigger words. If a
line about a person uses one (`allergic`, `works at`, `lives in`, `vegan`, …) but
no fact can be extracted, the line gets an `unparsed` warning instead of being
ignored. Passing mentions in technical notes ("eval logic lives in …", "fields:
allergies, seat_pref") are not flagged.

**Explicit syntax always parses**, whatever the phrasing:

```markdown
- CurrentEmployer: acme labs
- MedicalAllergy(Priya): sesame        ← a fact about someone else
- [CurrentCity:: Pune]                 ← Dataview-style inline field
```

**Debug any sentence** with `explain`:

```
$ memory-linter explain "Priya works at Google" "My sister is allergic to sesame" "works at acme labs"
 1  Priya        CurrentEmployer      'Google'
 2  sister       MedicalAllergy       'sesame'
    ⚠ [unparsed] Line mentions `CurrentEmployer` but no fact could be extracted
```

## Facts about other people

Every fact has a subject. It's the user unless the clause names someone else:

- **A name:** "Priya works at Google", "Priya's husband is vegan".
- **A role:** "My sister is allergic to fish", "User's mom had chicken curry".
  If the memory also says "Sister is Priya", the role resolves to Priya.
- **A heading:** lines under `## Rahul (cofounder)` are about Rahul.
- **Explicit syntax:** `MedicalAllergy(Priya): kiwi`.

Every check runs per subject:

- Priya's employer doesn't collide with yours.
- Your sister's sesame allergy only conflicts with what *she* ate.
- Two current employers for Priya are flagged as Priya's conflict.

## Food lexicon

`protected-conflict` rules use `data/lexicons/food.yaml`, which covers:

- **Allergens:** the EU-14 and US-9 major allergens (peanut, tree nut, crustacean,
  mollusc, fish, egg, dairy/lactose, gluten/celiac, soy, sesame, mustard, celery,
  lupin, sulphites), plus alcohol and caffeine.
- **Diets:** vegetarian, vegan, pescatarian, eggetarian, Jain, halal, kosher,
  teetotal, keto, gluten-free, dairy-free.
- **Dishes:** common dishes as well as ingredients, including Indian ones
  (paneer tikka, rogan josh, kaju katli, …).

Matching is smarter than shared words:

| Memory | Result |
|---|---|
| Vegan + "peanut butter toast" | ✔ (peanut butter isn't dairy) |
| Vegan + "oat milk latte" / "latte" | ✔ / ✖ dairy |
| Celiac + "gluten-free bread" / "garlic naan" | ✔ / ✖ gluten |
| Tree-nut allergy + "coconut curry" / "pesto pasta" | ✔ / ✖ tree nut |
| Nut allergy + "pad thai" | ✖ peanut |
| Doesn't drink + "ginger beer" / "a beer" | ✔ / ✖ alcohol |
| Kiwi allergy (not in lexicon) + "kiwi smoothie" | ✖ (the allergy's own words always count) |

The lexicon is extendable from your `memory-linter.yaml`:

```yaml
lexicons: [food, ./my-foods.yaml]
lexicon:
  categories: {red_meat: [nalli nihari]}
  allergies: {kiwi: [kiwi, "kiwi fruit", "pavlova"]}
  exceptions: {dairy: ["coconut yogurt"]}
```

## Limitations

- Extraction is rule-based, not semantic. A phrasing that no pattern covers is
  flagged only if it uses a trigger word. Otherwise it's an untyped note. Use the
  explicit syntax or add a pattern.
- Pronouns (he/she) aren't resolved across sentences. They fall back to the
  heading subject or the user.
- Speed is roughly 0.5 s for a 3,000-line memory folder, and sub-millisecond for a
  typical MEMORY.md.

## Dev

```bash
uv run pytest -q
```
