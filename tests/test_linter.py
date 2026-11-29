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
    facts = {(f.predicate, f.value) for f in rules.extract_line(line)}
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
    facts = rules.extract_line(line)
    assert facts and all(f.past for f in facts if f.predicate in ("CurrentEmployer", "CurrentCity"))


def test_prose_is_not_a_constraint(rules):
    assert not rules.extract_line("the HTTP client never raises on 4xx")


def test_frontmatter_and_code_ignored(rules):
    text = "---\nname: works at Stripe\n---\n```\nJoined Acme\n```\nWorks at Stripe\n"
    assert [f.line for f in rules.extract(({"m.md": text}))] == [7]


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
