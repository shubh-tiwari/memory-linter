"""Claude Code PreToolUse hook: lint Write/Edit/MultiEdit calls that touch memory files.

If the edit introduces a contradiction or drops a locked fact, Claude Code asks
you before applying it (or denies it outright with --deny).
"""

from __future__ import annotations

import fnmatch
import json
import sys
from pathlib import Path

from .core import Rules
from .gate import gate

DEFAULT_GLOBS = ["*/MEMORY.md", "*/CLAUDE.md", "*/memory/*.md", "*/memories/*.md"]


def _docs_for(path: Path) -> tuple[Path, dict[str, str]]:
    """Lint a memory directory as a whole; a lone file on its own."""
    if path.parent.name in ("memory", "memories"):
        root = path.parent
        docs = {str(f.relative_to(root)): f.read_text() for f in sorted(root.glob("*.md"))}
        return root, docs
    return path.parent, ({path.name: path.read_text()} if path.exists() else {})


def _apply(tool: str, inp: dict, old: str) -> str | None:
    if tool == "Write":
        return inp.get("content", "")
    edits = inp.get("edits") if tool == "MultiEdit" else [inp]
    new = old
    for e in edits or []:
        o, n = e.get("old_string", ""), e.get("new_string", "")
        if o not in new:
            return None
        new = new.replace(o, n) if e.get("replace_all") else new.replace(o, n, 1)
    return new


def decide(event: dict, rules: Rules, globs: list[str], deny: bool = False) -> dict | None:
    tool = event.get("tool_name", "")
    inp = event.get("tool_input") or {}
    if tool not in ("Write", "Edit", "MultiEdit") or not inp.get("file_path"):
        return None
    path = Path(inp["file_path"]).expanduser()
    if not any(fnmatch.fnmatch(str(path), g) for g in globs):
        return None
    root, old_docs = _docs_for(path)
    key = str(path.relative_to(root))
    new_text = _apply(tool, inp, old_docs.get(key, ""))
    if new_text is None:
        return None  # edit won't apply anyway; let Claude Code report it
    result = gate(rules, old_docs, {**old_docs, key: new_text})
    if result.ok:
        return None
    reason = "memory-linter: this memory edit " + (
        "was blocked" if deny else "needs your approval"
    ) + " (0 LLM tokens)\n" + "\n".join(f"• {r}" for r in result.reasons())
    if deny:
        reason += "\nDo not retry. Ask the user how to resolve the conflict."
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny" if deny else "ask",
            "permissionDecisionReason": reason,
        }
    }


def run(rules: Rules, globs: list[str] | None = None, deny: bool = False) -> int:
    try:
        event = json.load(sys.stdin)
        out = decide(event, rules, globs or DEFAULT_GLOBS, deny)
    except Exception as e:  # never break the user's session because of the linter
        print(f"memory-linter hook error (allowing): {e}", file=sys.stderr)
        return 0
    if out:
        print(json.dumps(out))
    return 0
