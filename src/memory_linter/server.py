"""MCP memory server that validates every write. The agent proposes; rules (and you) decide."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from .core import Rules
from .gate import gate
from .notify import notify
from .store import PendingQueue, append_line, replace_lines

INSTRUCTIONS = """\
Long-term memory about the user, guarded by memory-linter.
Call `remember` with ONE durable fact per call, phrased as a plain sentence
(e.g. "Works at Acme", "Allergic to shellfish"). Do not store jokes or one-off events
as permanent facts. If a write is rejected, do NOT retry or rephrase it to get around
the rule: tell the user it is waiting for their approval.
"""


def build_server(memory_file: Path, rules: Rules, notify_on_reject: bool = True) -> MCPServer:
    memory_file = memory_file.expanduser().resolve()
    queue = PendingQueue(memory_file)
    mcp = MCPServer("memory-linter", instructions=INSTRUCTIONS)

    def read() -> str:
        return memory_file.read_text() if memory_file.exists() else "# Memory\n"

    def reject(kind: str, statement: str, result, conflicting: list[str]) -> str:
        reasons = result.reasons()
        p = queue.add(kind, statement, reasons, conflicting)
        if notify_on_reject:
            notify("🧠 memory-linter: approval needed", reasons[0][:180], subtitle=f"#{p.id} {statement[:60]}")
        bullet = "\n".join(f"  • {r}" for r in reasons)
        return (
            f"⛔ NOT SAVED: this memory write conflicts with existing memory (0 LLM tokens).\n{bullet}\n"
            f"Queued for human review as #{p.id}. Do not retry. Tell the user they can approve it with:\n"
            f"  memory-linter resolve {memory_file} {p.id} accept   (or: discard)"
        )

    @mcp.tool()
    def remember(statement: str) -> str:
        """Propose ONE durable fact about the user to store in long-term memory."""
        statement = " ".join(statement.split())
        text = read()
        candidate = f"- {statement.rstrip('.')} ({date.today().isoformat()})"
        name = memory_file.name
        result = gate(rules, {name: text}, {name: text.rstrip("\n") + "\n" + candidate + "\n"})
        if result.ok:
            line = append_line(memory_file, statement)
            facts = rules.extract_line(line)
            typed = ", ".join(f"{f.predicate}={f.value}" for f in facts) or "untyped note"
            return f"✓ Saved ({typed}): {line}"
        new_line_no = len(text.rstrip("\n").splitlines()) + 1
        conflicting = sorted({f.text for v in result.introduced for f in v.facts if f.line != new_line_no})
        return reject("remember", statement, result, conflicting)

    @mcp.tool()
    def forget(query: str) -> str:
        """Remove memory lines containing `query` (case-insensitive)."""
        text = read()
        hits = [ln for ln in text.splitlines() if query.lower() in ln.lower() and not ln.lstrip().startswith("#")]
        if not hits:
            return f"No memory lines contain {query!r}."
        name = memory_file.name
        kept = "\n".join(ln for ln in text.splitlines() if ln not in hits) + "\n"
        result = gate(rules, {name: text}, {name: kept})
        if result.removed_locked:
            return reject("forget", query, result, [h.strip() for h in hits])
        n = replace_lines(memory_file, {h.strip(): None for h in hits})
        return f"✓ Forgot {n} line(s)."

    @mcp.tool()
    def recall(query: str = "") -> str:
        """Return memory lines matching `query`, or the whole memory if empty."""
        text = read()
        if not query:
            return text
        hits = [ln for ln in text.splitlines() if query.lower() in ln.lower()]
        return "\n".join(hits) or f"Nothing about {query!r}."

    @mcp.tool()
    def lint_memory() -> str:
        """Check the whole memory file for contradictions."""
        report = rules.lint({memory_file.name: read()})
        if not report.violations:
            return f"✓ {len(report.facts)} facts, no conflicts."
        return "\n".join(f"[{v.severity}] [{v.rule}] {v.message}" for v in report.violations)

    @mcp.tool()
    def pending_reviews() -> str:
        """List memory writes waiting for the user's approval."""
        items = queue.load()
        if not items:
            return "No pending reviews."
        return "\n".join(f"#{p.id} {p.kind}: {p.statement} — {'; '.join(p.reasons)}" for p in items)

    return mcp
