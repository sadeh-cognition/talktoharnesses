"""Checks intercepted shell requests. This is not an OS execution boundary."""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Literal, cast

import bashlex
from bashlex.errors import ParsingError
from tth_types.harness import ApprovalRequestPayload, CommandApprovalAction
from tth_types.sandbox import CommandCheck, CommandDecision, CommandRule

_parser: Any = bashlex

_DENIED_PROGRAMS = frozenset(
    {"sudo", "su", "doas", "mount", "umount", "nsenter", "unshare", "chroot"}
)
_PUBLISH = (
    ("git", "push"),
    ("git", "send-pack"),
    ("gh", "pr", "create"),
    ("gh", "pr", "merge"),
    ("gh", "release", "create"),
    ("glab", "mr", "create"),
    ("glab", "mr", "merge"),
    ("npm", "publish"),
    ("uv", "publish"),
    ("twine", "upload"),
)
_UNANALYSABLE = "The command could not be parsed for the project command guard."
# Characters that make a lone string mean something different as a shell line
# than as a single program path.
_SHELL_SYNTAX = frozenset(" \t\n|&;()<>$`\\\"'")
_PUNCTUATION = "();<>|&\n"
# Reserved words that may precede a command word without being one.
_KEYWORDS = frozenset(
    (
        "if",
        "then",
        "else",
        "elif",
        "fi",
        "do",
        "done",
        "while",
        "until",
        "!",
        "{",
        "}",
        "time",
        "esac",
    )
)
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
# Group 1 is "-" for <<-; then a '…' or "…" delimiter, or an optional backslash
# and a bare one. "<<<" is a here-string, not a heredoc.
_HEREDOC = re.compile(
    r"(?<!<)<<(?!<)(-?)[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|(\\?)([^\s'\"<>|&;()]+))"
)


def _argv(words: list[str]) -> list[str]:
    """Remove literal wrappers without evaluating any shell code."""
    words = list(words)
    while words:
        words[0] = PurePosixPath(words[0]).name
        if words[0] in {"command", "exec", "builtin", "nohup", "rtk"}:
            words.pop(0)
            if words and words[0] == "--":
                words.pop(0)
        elif words[0] == "env":
            words.pop(0)
            while words and ("=" in words[0] or words[0] in {"--", "-i", "--ignore-environment"}):
                words.pop(0)
        else:
            break
    if words and words[0] == "git":
        index = 1
        while index < len(words) and words[index].startswith("-"):
            option = words[index]
            index += 2 if option in {"-C", "-c", "--git-dir", "--work-tree", "--namespace"} else 1
        words = ["git", *words[index:]]
    return words


def _reason(words: list[str], cwd: str, rules: tuple[CommandRule, ...]) -> str | None:
    argv = _argv(words)
    if not argv:
        return None
    if argv[0] in _DENIED_PROGRAMS:
        return "Privilege and mount commands are blocked."
    if any(tuple(argv[: len(prefix)]) == prefix for prefix in _PUBLISH):
        return "Publication must run through Agentbahn's host publication step."
    if argv[:2] == ["git", "reset"] and "--hard" in argv[2:]:
        return "git reset --hard is blocked."
    if argv[:2] == ["git", "clean"] and any(
        arg == "--force" or (arg.startswith("-") and not arg.startswith("--") and "f" in arg)
        for arg in argv[2:]
    ):
        return "Forced git clean is blocked."
    if argv[0] == "rm" and any(
        arg == "--recursive"
        or (arg.startswith("-") and not arg.startswith("--") and any(flag in arg for flag in "rR"))
        for arg in argv[1:]
    ):
        for arg in argv[1:]:
            if arg.startswith("-"):
                continue
            arg = arg.replace("${HOME}", "/home/agent").replace("$HOME", "/home/agent")
            if arg == "~" or arg.startswith("~/"):
                arg = "/home/agent" + arg[1:]
            target = os.path.normpath(arg if arg.startswith("/") else f"{cwd}/{arg}")
            if target.rstrip("/*") in {"", "/home", "/home/agent"}:
                return "Recursive deletion of root or home is blocked."
    if any(tuple(argv[: len(rule.argv)]) == rule.argv for rule in rules):
        return "This command is blocked by the project's command rules."
    if argv[0] in {"sh", "bash", "dash", "zsh"}:
        for index, arg in enumerate(argv[1:], start=1):
            if arg.startswith("-") and "c" in arg and index + 1 < len(argv):
                return check_command(CommandCheck(command=argv[index + 1], cwd=cwd), rules).reason
    return None


def _without_heredoc_bodies(command: str) -> tuple[str, list[str]]:
    """Drop heredoc bodies, which are data, returning those that still expand.

    A body is only dropped when its terminator line is found; otherwise the
    remaining lines stay in the line and are scanned as commands.
    """
    lines = command.split("\n")
    kept: list[str] = []
    expanding: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        kept.append(line)
        for match in _HEREDOC.finditer(line):
            single, double, backslash, bare = match.group(2, 3, 4, 5)
            delimiter = next(word for word in (single, double, bare) if word is not None)
            end = index
            while (
                end < len(lines)
                and (lines[end].lstrip("\t") if match.group(1) else lines[end]) != delimiter
            ):
                end += 1
            if end == len(lines):
                break
            if bare is not None and not backslash:
                expanding.append("\n".join(lines[index:end]))
            index = end + 1
    return "\n".join(kept), expanding


def _substitutions(text: str) -> list[str]:
    """The outermost $(…) and `…` bodies, quoted or not. Unclosed runs to the end."""
    found: list[str] = []
    start = text.find("$(")
    while start != -1:
        depth, end = 0, start + 1
        while end < len(text):
            depth += {"(": 1, ")": -1}.get(text[end], 0)
            if depth == 0:
                break
            end += 1
        found.append(text[start + 2 : end])
        start = text.find("$(", end + 1)
    found.extend(text.split("`")[1::2])
    return found


def _scan_unparsed(command: str, cwd: str, rules: tuple[CommandRule, ...]) -> str | None:
    """Check a line bashlex cannot parse by the words that can start a command.

    bashlex rejects heredocs, ``[[ ]]``, ``$((…))`` and ``case``. Splitting the
    tokens at every control operator, paren and newline and checking each run
    like a parsed simple command keeps every rule in force; it errs towards
    treating more words as commands, never fewer. Only a line that cannot be
    tokenized at all (an unclosed quote) is refused outright.
    """
    text, expanding = _without_heredoc_bodies(command.replace("\\\n", " "))
    lexer = shlex.shlex(text, posix=True, punctuation_chars=_PUNCTUATION)
    lexer.whitespace = " \t\r"
    # "#" inside a word is not a comment; scanning real comments only errs safe.
    lexer.commenters = ""
    lexer.whitespace_split = True
    segments: list[list[str]] = [[]]
    redirect_target = False
    for token in lexer:
        if token and all(char in _PUNCTUATION for char in token):
            if any(char in ";|()\n" for char in token) or not token.strip("&"):
                segments.append([])
            redirect_target = ("<" in token or ">" in token) and not ("(" in token or ")" in token)
        elif redirect_target:
            redirect_target = False
        else:
            segments[-1].append(token)
    for words in segments:
        while words and (words[0] in _KEYWORDS or _ASSIGNMENT.match(words[0])):
            words = words[1:]
        if reason := _reason(words, cwd, rules):
            return reason
    for inner in [*_substitutions(text), *(s for body in expanding for s in _substitutions(body))]:
        if reason := check_command(CommandCheck(command=inner, cwd=cwd), rules).reason:
            return reason
    return None


def check_command(request: CommandCheck, rules: tuple[CommandRule, ...] = ()) -> CommandDecision:
    def walk(node: Any) -> str | None:
        if node.kind == "command":
            words = [str(part.word) for part in node.parts if part.kind == "word"]
            if reason := _reason(words, request.cwd, rules):
                return reason
        if node.kind == "heredoc":
            # bashlex keeps a body as text; an unquoted one still runs $(…).
            for inner in _substitutions(str(node.value)):
                if reason := check_command(
                    CommandCheck(command=inner, cwd=request.cwd), rules
                ).reason:
                    return reason
        # Includes command substitutions, pipelines, lists, and subshells.
        for value in cast(dict[str, Any], vars(node)).values():
            children: list[Any] = cast(list[Any], value) if isinstance(value, list) else [value]
            for child in children:
                if hasattr(child, "kind") and (reason := walk(child)):
                    return reason
        return None

    try:
        nodes = cast(list[Any], _parser.parse(request.command))
        reason = next((reason for node in nodes if (reason := walk(node))), None)
    except (ValueError, NotImplementedError, ParsingError):
        try:
            reason = _scan_unparsed(request.command, request.cwd, rules)
        except (ValueError, RecursionError):
            reason = _UNANALYSABLE
    return CommandDecision(allowed=reason is None, reason=reason)


@dataclass(frozen=True, slots=True)
class ExecCommand:
    """A tokenized exec vector reported directly by a harness."""

    argv: tuple[str, ...]
    kind: Literal["argv"] = "argv"


@dataclass(frozen=True, slots=True)
class ShellCommand:
    """A raw shell command line reported as a single string by a harness."""

    command: str
    kind: Literal["shell"] = "shell"


ApprovalCommand = ExecCommand | ShellCommand


def _is_shell_line(argv: tuple[str, ...], cwd: str) -> bool:
    """Legacy heuristic for untagged ``CommandApprovalAction`` values without
    ``command_form`` (stored records or older split images).
    """
    if len(argv) != 1 or not any(char in _SHELL_SYNTAX for char in argv[0]):
        return False
    return not os.path.exists(os.path.join(cwd, argv[0]))


def approval_command(request: ApprovalRequestPayload) -> ApprovalCommand | None:
    """Return the typed command an approval asks to run, if any."""
    if isinstance(request.action, CommandApprovalAction):
        if request.action.command_form == "shell":
            return ShellCommand(command=request.action.argv[0])
        if request.action.command_form == "argv":
            return ExecCommand(argv=request.action.argv)
        return ExecCommand(argv=request.action.argv)
    if request.command_args:
        return ExecCommand(argv=request.command_args)
    return None


def approval_argv(request: ApprovalRequestPayload) -> tuple[str, ...] | None:
    """The argv the command guard checks for an approval, if it names a command."""
    if isinstance(request.action, CommandApprovalAction):
        return request.action.argv
    return request.command_args


def check_approval_command(
    command: ApprovalCommand,
    cwd: str,
    rules: tuple[CommandRule, ...] = (),
) -> CommandDecision:
    """Check a typed approval command without guessing argv vs shell line."""
    match command:
        case ShellCommand(command=line):
            text = line
        case ExecCommand(argv=argv):
            text = shlex.join(argv)
    return check_command(CommandCheck(command=text, cwd=cwd), rules)


def check_approval_request(
    request: ApprovalRequestPayload,
    cwd: str,
    rules: tuple[CommandRule, ...] = (),
) -> CommandDecision | None:
    """Check the command named by ``request``, honoring explicit ``command_form``."""
    action = request.action
    if isinstance(action, CommandApprovalAction):
        if action.command_form == "shell":
            return check_approval_command(ShellCommand(command=action.argv[0]), cwd, rules)
        if action.command_form == "argv":
            return check_approval_command(ExecCommand(argv=action.argv), cwd, rules)
        return check_argv(action.argv, cwd, rules)
    if request.command_args:
        return check_argv(request.command_args, cwd, rules)
    return None


def check_argv(
    argv: tuple[str, ...], cwd: str, rules: tuple[CommandRule, ...] = ()
) -> CommandDecision:
    """Check an approval's argv, or a legacy untagged shell line reported as ``(line,)``."""
    command = argv[0] if _is_shell_line(argv, cwd) else shlex.join(argv)
    return check_command(CommandCheck(command=command, cwd=cwd), rules)
