"""JSON-Schema definitions for ``tth-harness`` built-in coding tools."""

from __future__ import annotations

from tth_harness.providers.base import ToolDefinition

BUILTIN_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="read_file",
        description=(
            "Read text contents of a file, optionally specifying 1-based start_line and end_line."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "File path (relative to working directory or absolute).",
                },
                "start_line": {"type": "integer", "minimum": 1},
                "end_line": {"type": "integer", "minimum": 1},
            },
            "required": ["path"],
        },
    ),
    ToolDefinition(
        name="write_file",
        description="Create or overwrite a file inside the writable workspace.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    ),
    ToolDefinition(
        name="edit_file",
        description="Replace an exact occurrence of old_text with new_text in a writable file.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
                "replace_all": {"type": "boolean"},
            },
            "required": ["path", "old_text", "new_text"],
        },
    ),
    ToolDefinition(
        name="glob",
        description="Find files matching a glob pattern under a directory.",
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Glob pattern such as '**/*.py'."},
                "path": {
                    "type": "string",
                    "description": "Base directory (default: working directory).",
                },
            },
            "required": ["pattern"],
        },
    ),
    ToolDefinition(
        name="grep",
        description="Search file contents using a regular expression.",
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "path": {
                    "type": "string",
                    "description": "File or directory to search (default: working directory).",
                },
            },
            "required": ["pattern"],
        },
    ),
    ToolDefinition(
        name="run_shell",
        description="Execute a shell command in the working directory.",
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "cwd": {"type": "string"},
                "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 600},
            },
            "required": ["command"],
        },
    ),
    ToolDefinition(
        name="ask_user",
        description="Ask the user a clarifying question when requirements are ambiguous.",
        parameters={
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "allow_other": {"type": "boolean"},
            },
            "required": ["question"],
        },
    ),
)
