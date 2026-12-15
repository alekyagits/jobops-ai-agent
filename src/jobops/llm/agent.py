"""AgentMCPBackend: the work is done by an agent session that connects over MCP.

JobOps cannot call the agent, so ``work`` only reports what is waiting. The session pulls
tasks with ``pending`` and ``task`` and hands results to ``accept``; the MCP server
(JOB-42) exposes those three as tools.
"""

from __future__ import annotations

from jobops.llm.base import LLMBackend, WorkReport


class AgentMCPBackend(LLMBackend):
    name = "agent-mcp"

    def work(self, kind: str, limit: int) -> WorkReport:
        return WorkReport(waiting=len(self.pending(kind, limit)))
