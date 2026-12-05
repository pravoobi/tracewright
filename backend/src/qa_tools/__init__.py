"""qa-tools: the only MCP server an authoring agent gets (spec §4.2).

Verification tools wrap the existing live-app code; `submit_*` tools are the only
way a step's result leaves the agent, and only a schema-valid submission is ever
written to disk. See docs/features/coding-agent-backend.md.
"""
