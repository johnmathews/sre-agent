"""Every ``ClaudeAgentOptions`` the app builds comes from ``isolated_options``, so the CLI never loads the host's setup.

The Agent SDK starts the Claude Code CLI as a subprocess, and by default the CLI loads whatever Claude Code setup it
finds on the machine: user and project settings, installed plugins with their skills and MCP servers, user MCP
servers, the signed-in account's claude.ai connectors, CLAUDE.md files and auto-memory. On a developer machine that
was 425 tools and a first API call writing 259,138 cache tokens; the eval judge overflowed Haiku's 200k context.
It also put tools in reach that this read-only agent must never have (claude.ai Gmail and Slack can send), and the
agent then ran with ``permission_mode="bypassPermissions"``, which approves any loaded tool whatever
``allowed_tools`` says. ``build_sdk_options`` now uses ``dontAsk``, which denies every tool not in ``allowed_tools``.

What ``isolated_options`` turns off, and the mechanism (claude-agent-sdk 0.2.189, bundled CLI 2.1.332):

- filesystem settings, and with them installed plugins and their hooks: ``setting_sources=[]``
  (``--setting-sources=``). ``None`` would load every source.
- every MCP server not passed in ``mcp_servers`` (user, project, plugin, claude.ai): ``strict_mcp_config=True``
  (``--strict-mcp-config``).
- the claude.ai connector fetch at startup: ``ENABLE_CLAUDEAI_MCP_SERVERS=false``. No option exists;
  ``strict_mcp_config`` already keeps the connectors out of the session.
- built-in tools: ``tools=[]`` (``--tools ""``). MCP tools are not built-ins and still load.
- skills and slash commands: ``skills=[]`` and ``--disable-slash-commands`` (``extra_args``). The CLI's bundled
  skills stay listed without the flag.
- CLAUDE.md files: ``CLAUDE_CODE_DISABLE_CLAUDE_MDS=1``. No option targets them; ``setting_sources=[]`` only
  leaves out the project source.
- auto-memory: ``{"autoMemoryEnabled": false}`` through ``settings`` (the flag-settings layer).

The CLI's own built-in plugins (``cc-plugin-*@builtin``) still load: they ship inside the CLI, not on the host.
"""

import json
from pathlib import Path

from claude_agent_sdk import ClaudeAgentOptions
from claude_agent_sdk.types import McpServerConfig, PermissionMode

# Merged over the caller's env, last, so no caller can turn them back on.
ISOLATION_ENV: dict[str, str] = {
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
    "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
}
ISOLATION_SETTINGS = json.dumps({"autoMemoryEnabled": False})


def isolated_options(
    *,
    model: str | None,
    system_prompt: str | None = None,
    mcp_servers: dict[str, McpServerConfig] | str | Path | None = None,
    allowed_tools: list[str] | None = None,
    disallowed_tools: list[str] | None = None,
    permission_mode: PermissionMode | None = None,
    max_turns: int | None = None,
    include_partial_messages: bool = False,
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
) -> ClaudeAgentOptions:
    """``ClaudeAgentOptions`` with the CLI isolated from the host's Claude Code setup (see the module docstring).

    Takes only the fields the app sets itself: the isolation fields are not parameters, so a caller cannot override
    them. ``env`` is kept, with ``ISOLATION_ENV`` merged over it.
    """
    return ClaudeAgentOptions(
        model=model,
        system_prompt=system_prompt,
        mcp_servers=mcp_servers if mcp_servers is not None else {},
        allowed_tools=list(allowed_tools or []),
        disallowed_tools=list(disallowed_tools or []),
        permission_mode=permission_mode,
        max_turns=max_turns,
        include_partial_messages=include_partial_messages,
        env={**(env or {}), **ISOLATION_ENV},
        cwd=cwd,
        setting_sources=[],
        strict_mcp_config=True,
        tools=[],
        skills=[],
        settings=ISOLATION_SETTINGS,
        extra_args={"disable-slash-commands": None},
    )
