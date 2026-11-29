import json
from pathlib import Path

import anyio
import pytest
from mcp import Client

from memory_linter.core import Rules, load_docs
from memory_linter.gate import gate
from memory_linter.hook import decide
from memory_linter.server import build_server
from memory_linter.store import PendingQueue, apply_pending, autofix

EXAMPLE = Path(__file__).parents[1] / "examples" / "MEMORY.md"


@pytest.fixture(scope="module")
def rules() -> Rules:
    return Rules.load()


def lint(rules, text):
    return rules.lint({"MEMORY.md": text})


def rule_names(report):
    return sorted(v.rule for v in report.errors)


# ------------------------------------------------------------------ extraction


@pytest.mark.parametrize(
    "line,pred,value",
    [
        ("Works at Stripe as a backend engineer", "CurrentEmployer", "Stripe"),
        ("Joined Bank of America last week", "CurrentEmployer", "Bank of America"),
        ("Works at Booking.com", "CurrentEmployer", "Booking.com"),
        ("Moved to Gurugram for the new role", "CurrentCity", "Gurugram"),
        ("Allergic to shellfish (2025-01-01)", "MedicalAllergy", "shellfish"),
        ("Sister is Priya", "CloseFamily", "Priya"),
        ("Priya is the user's sister", "CloseFamily", "Priya"),
        ("Is vegetarian", "DietaryRestriction", "vegetarian"),
    ],
)
def test_extracts(rules, line, pred, value):
    facts = {(f.predicate, f.value) for f in rules.extract_line(line)[0]}
    assert (pred, value) in facts


@pytest.mark.parametrize(
    "line",
    [
        "Used to work at Flipkart",
        "Previously: Works at Stripe",
        "- ~~Works at Stripe~~ (2025-01-01)",
        "Worked at Infosys for two years",
        "Formerly lived in Pune, then moved on",
    ],
)
def test_past_facts_are_not_active(rules, line):
    facts, _ = rules.extract_line(line)
    assert facts and all(f.past for f in facts if f.predicate in ("CurrentEmployer", "CurrentCity"))


def test_prose_is_not_a_constraint(rules):
    assert rules.extract_line("the HTTP client never raises on 4xx") == ([], [])


def test_frontmatter_and_code_ignored(rules):
    text = "---\nname: works at Stripe\n---\n```\nJoined Acme\n```\nWorks at Stripe\n"
    assert [f.line for f in rules.extract({"m.md": text})[0]] == [7]


# ------------------------------------------------------------------ validation


def test_example_file_has_all_five_conflicts(rules):
    report = rules.lint(load_docs(EXAMPLE))
    assert rule_names(report) == ["disjoint", "max-count", "max-count", "protected-fact", "protected-fact"]
    assert [v.rule for v in report.warnings] == ["duplicate"]


def test_same_value_twice_is_not_a_cardinality_error(rules):
    assert not lint(rules, "- Works at Stripe\n- Joined Stripe Inc\n").errors


def test_past_employer_does_not_conflict(rules):
    assert not lint(rules, "- Used to work at Flipkart\n- Works at Stripe\n").errors


def test_allergen_lexicon(rules):
    r = lint(rules, "- Allergic to shellfish\n- Ordered garlic prawns\n")
    assert rule_names(r) == ["protected-fact"]


def test_vegan_vs_cheese(rules):
    assert rule_names(lint(rules, "- Is vegan\n- Loves cheese pizza\n")) == ["protected-fact"]


def test_clean_memory(rules):
    r = lint(rules, "- Works at Acme\n- Lives in Pune\n- Allergic to dust\n- Loves mango lassi\n")
    assert not r.violations


# ------------------------------------------------------------------ fix


def test_autofix_archives_older_values_only(rules, tmp_path):
    f = tmp_path / "MEMORY.md"
    f.write_text("- Lives in Pune, loves chai (2024-01-01)\n- Moved to Delhi (2025-01-01)\n")
    changed = autofix(rules, f, rules.lint(load_docs(f)))
    assert changed == {"MEMORY.md": [1]}
    assert f.read_text().splitlines()[0] == "- ~~Lives in Pune~~, loves chai (2024-01-01)"
    assert not rules.lint(load_docs(f)).errors


def test_autofix_never_touches_locked(rules, tmp_path):
    f = tmp_path / "MEMORY.md"
    f.write_text("- Home address: 1 Main St\n- Home address: 9 Elm Rd\n")
    assert autofix(rules, f, rules.lint(load_docs(f))) == {}


# ------------------------------------------------------------------ gate / hook


def test_gate_flags_only_new_problems(rules):
    old = {"m.md": "- Works at Stripe\n- Joined Acme\n"}  # already broken
    assert gate(rules, old, {"m.md": old["m.md"] + "- Loves pizza\n"}).ok
    assert not gate(rules, old, {"m.md": old["m.md"] + "- Moved to Pune\n- Lives in Goa\n"}).ok


def test_gate_flags_locked_removal(rules):
    r = gate(rules, {"m.md": "- Allergic to shellfish\n"}, {"m.md": "- No allergies\n"})
    assert [f.predicate for f in r.removed_locked] == ["MedicalAllergy"]


def test_hook_asks_on_memory_dir_conflict(rules, tmp_path):
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "health.md").write_text("User is allergic to shellfish.\n")
    event = {"tool_name": "Write", "tool_input": {"file_path": str(mem / "food.md"), "content": "Loves prawns."}}
    out = decide(event, rules, ["*/memory/*.md"])
    assert out["hookSpecificOutput"]["permissionDecision"] == "ask"
    event["tool_input"]["content"] = "Loves mangoes."
    assert decide(event, rules, ["*/memory/*.md"]) is None


def test_hook_edit_and_deny(rules, tmp_path):
    f = tmp_path / "MEMORY.md"
    f.write_text("- Works at Stripe\n")
    event = {"tool_name": "Edit", "tool_input": {"file_path": str(f), "old_string": "Stripe", "new_string": "Stripe\n- Joined Acme"}}
    out = decide(event, rules, ["*/MEMORY.md"], deny=True)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert decide({**event, "tool_name": "Read"}, rules, ["*/MEMORY.md"]) is None


# ------------------------------------------------------------------ MCP server + human loop


def test_server_rejects_then_human_accepts(rules, tmp_path):
    f = tmp_path / "MEMORY.md"
    f.write_text("# Memory\n- Works at Stripe (2025-01-01)\n- Allergic to peanuts\n")

    async def go():
        async with Client(build_server(f, rules, notify_on_reject=False)) as c:
            ok = await c.call_tool("remember", {"statement": "Prefers aisle seats"})
            bad = await c.call_tool("remember", {"statement": "Joined Acme"})
            forget = await c.call_tool("forget", {"query": "peanut"})
            return ok.content[0].text, bad.content[0].text, forget.content[0].text

    ok, bad, forget = anyio.run(go)
    assert ok.startswith("✓ Saved")
    assert "NOT SAVED" in bad and "max-count" in bad
    assert "NOT SAVED" in forget and "MedicalAllergy" in forget
    assert "Acme" not in f.read_text() and "peanuts" in f.read_text()

    q = PendingQueue(f)
    items = {p.kind: p for p in q.load()}
    apply_pending(f, q.pop(items["remember"].id))
    text = f.read_text()
    assert "- Previously: Works at Stripe (2025-01-01)" in text and "Joined Acme" in text
    assert not rules.lint(load_docs(f)).errors
    assert json.loads(q.path.read_text())[0]["kind"] == "forget"


# ------------------------------------------------------------------ recall: nothing silently ignored


def explain(rules, *lines):
    return rules.lint({"m.md": "\n".join(f"- {l}" for l in lines)})


def test_unparsed_trigger_is_flagged(rules):
    r = explain(rules, "works at acme labs")  # lowercase company: no pattern matches
    assert [(v.rule, v.facts[0].predicate) for v in r.warnings] == [("unparsed", "CurrentEmployer")]


def test_mentions_in_technical_prose_are_not_flagged(rules):
    r = explain(rules, "eval logic lives in the orchestrator", "It now lives in docs/plan.md",
                "fields: allergies, seat_pref, meal", "no endpoint; lives in", "Allergies: none")
    assert not r.violations


def test_explicit_syntax_always_parses(rules):
    r = explain(rules, "CurrentEmployer: acme labs", "[CurrentCity:: pune]", "MedicalAllergy(Priya): kiwi")
    got = {(f.subject, f.predicate, f.value) for f in r.facts}
    assert got == {("user", "CurrentEmployer", "acme labs"), ("user", "CurrentCity", "pune"),
                   ("Priya", "MedicalAllergy", "kiwi")}


@pytest.mark.parametrize("line,pred", [
    ("Backend engineer at Razorpay", "CurrentEmployer"),
    ("Got an offer from Zomato", "CurrentEmployer"),
    ("Based out of Hyderabad", "CurrentCity"),
    ("Is lactose intolerant", "MedicalAllergy"),
    ("Can't eat gluten", "MedicalAllergy"),
    ("Doesn't eat pork", "DietaryRestriction"),
    ("Avoids dairy", "DietaryRestriction"),
])
def test_broader_phrasings(rules, line, pred):
    assert pred in {f.predicate for f in rules.extract_line(line)[0]}


# ------------------------------------------------------------------ subjects


def test_facts_about_other_people_are_scoped(rules):
    r = explain(rules, "Works at Stripe", "Priya works at Google", "Priya is allergic to sesame", "Loves hummus")
    assert not r.errors  # Priya's job and allergy don't collide with the user's
    assert {(f.subject, f.predicate) for f in r.facts} >= {("user", "CurrentEmployer"), ("Priya", "CurrentEmployer")}


def test_conflicts_within_another_person(rules):
    r = explain(rules, "Priya works at Google", "Priya joined Microsoft", "Priya is allergic to sesame", "Priya loves hummus")
    assert sorted(v.rule for v in r.errors) == ["max-count", "protected-fact"]
    assert all("of Priya" in v.message for v in r.errors)


def test_role_alias_resolves_to_person(rules):
    r = explain(rules, "Sister is Priya", "My sister is allergic to fish", "Priya had fish curry")
    assert [v.rule for v in r.errors] == ["protected-fact"]


def test_heading_scopes_subject(rules):
    r = rules.lint({"m.md": "- Is vegetarian\n## Rahul (cofounder)\n- Is vegan\n- Loves paneer tikka\n## Me\n- Loves paneer tikka\n"})
    assert [v.message for v in r.errors] == ["`Consumed` of Rahul contradicts locked `DietaryRestriction` (paneer tikka → dairy)"]


def test_user_words_and_not_names(rules):
    facts, _ = rules.extract_line("User's mom had chicken curry")
    assert facts[0].subject == "mom"
    facts, _ = rules.extract_line("Has a peanut allergy")
    assert (facts[0].subject, facts[0].value) == ("user", "peanut")


# ------------------------------------------------------------------ lexicon


@pytest.mark.parametrize("restriction,food,hit", [
    ("Is vegan", "Had peanut butter toast", False),
    ("Is vegan", "Had an oat milk latte", False),
    ("Is vegan", "Had a latte", True),
    ("Is vegetarian", "Had a veggie burger", False),
    ("Is vegetarian", "Had a cheeseburger", True),
    ("Is halal", "Ordered pepperoni pizza", True),
    ("Is jain", "Had aloo paratha with onion", True),
    ("Is celiac", "Ate gluten-free bread", False),
    ("Is celiac", "Ate garlic naan", True),
    ("Allergic to eggs", "Ate eggless cake", False),
    ("Allergic to eggs", "Ate a mayo sandwich", True),
    ("Allergic to tree nuts", "Had coconut curry", False),
    ("Allergic to tree nuts", "Had pesto pasta", True),
    ("Has a nut allergy", "Had pad thai", True),
    ("Allergic to shellfish", "Ordered garlic prawns", True),
    ("Is allergic to kiwi", "Had a kiwi smoothie", True),        # not in lexicon: own words still count
    ("Doesn't drink", "Had a beer", True),
    ("Doesn't drink", "Had a ginger beer", False),
])
def test_food_lexicon(rules, restriction, food, hit):
    assert bool(explain(rules, restriction, food).errors) is hit


def test_lexicon_extendable_from_rules(tmp_path):
    from memory_linter.core import DEFAULT_RULES
    import yaml
    raw = yaml.safe_load(DEFAULT_RULES.read_text())
    raw["lexicon"] = {"categories": {"red_meat": ["nalli nihari"]}}
    p = tmp_path / "memory-linter.yaml"
    p.write_text(yaml.safe_dump(raw))
    r = Rules.load(p)
    assert explain(r, "Is vegetarian", "Had nalli nihari").errors


def test_server_asks_for_explicit_predicate_then_saves(rules, tmp_path):
    f = tmp_path / "MEMORY.md"
    f.write_text("# Memory\n")

    async def go():
        async with Client(build_server(f, rules, notify_on_reject=False)) as c:
            a = await c.call_tool("remember", {"statement": "works at acme labs"})
            b = await c.call_tool("remember", {"statement": "acme labs", "predicate": "CurrentEmployer"})
            d = await c.call_tool("remember", {"statement": "sesame", "predicate": "MedicalAllergy", "subject": "Priya"})
            return a.content[0].text, b.content[0].text, d.content[0].text

    a, b, d = anyio.run(go)
    assert "NOT SAVED" in a and 'predicate="CurrentEmployer"' in a
    assert b.startswith("✓ Saved (CurrentEmployer=acme labs)")
    assert "MedicalAllergy=sesame [Priya]" in d
