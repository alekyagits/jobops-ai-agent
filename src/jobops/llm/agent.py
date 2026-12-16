"""AgentMCPBackend: the work is done by an agent session that connects over MCP.

JobOps cannot call the agent, so ``work`` only reports what is waiting. The session pulls
it through the MCP server (``jobops.mcp_server``): ``pending`` and ``accept`` are tools
there. The context of ``task`` is split over several tools, so that a session scoring 30
postings reads the profile and the experience bank once.
"""

from __future__ import annotations

from jobops.llm.base import LLMBackend, WorkReport


class AgentMCPBackend(LLMBackend):
    name = "agent-mcp"

    def work(self, kind: str, limit: int) -> WorkReport:
        return WorkReport(waiting=len(self.pending(kind, limit)))
