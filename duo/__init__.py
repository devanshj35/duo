"""DUO — Claude Code x OpenAI Codex pair orchestrator."""
from duo.cli import (CliAgent, ClaudeAgent, CodexAgent, DuoError, DuoJob,
                     Subtask, main)

__version__ = "0.1.0"
__all__ = ["CliAgent", "ClaudeAgent", "CodexAgent", "DuoError", "DuoJob",
           "Subtask", "main"]
