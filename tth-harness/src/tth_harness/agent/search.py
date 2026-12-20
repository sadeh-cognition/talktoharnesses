"""Pure filesystem glob matching and Python fallback search helpers."""

from __future__ import annotations

import functools
import os
import re
from pathlib import Path

IGNORED_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__"})
MAX_GLOB_RESULTS = 500
MAX_GREP_RESULTS = 200


@functools.lru_cache(maxsize=256)
def compile_glob_pattern(pattern: str) -> tuple[re.Pattern[str], bool]:
    """Compile a POSIX glob supporting ``**`` directory wildcards.

    Returns ``(regex, has_slash)``. Patterns without ``/`` match the basename
    so ``*.py`` finds nested files; patterns containing ``/`` match the whole
    relative path so ``src/*.py`` stays single-level while ``**/*.py`` matches
    both top-level and nested files. Raises :class:`re.error` on malformed
    character classes (such as ``[]`` or ``[z-a]``).
    """
    normalized = pattern.replace("\\", "/")
    has_slash = "/" in normalized
    parts: list[str] = ["^"]
    i = 0
    length = len(normalized)
    while i < length:
        if normalized.startswith("**/", i):
            parts.append("(?:.+/)?")
            i += 3
        elif normalized.startswith("**", i):
            parts.append(".*")
            i += 2
        elif normalized[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif normalized[i] == "?":
            parts.append("[^/]")
            i += 1
        elif normalized[i] == "[":
            close = normalized.find("]", i + 1)
            if close == -1:
                parts.append(r"\[")
                i += 1
            else:
                body = normalized[i + 1 : close]
                if body.startswith("!"):
                    body = "^" + body[1:]
                parts.append(f"[{body}]")
                i = close + 1
        else:
            parts.append(re.escape(normalized[i]))
            i += 1
    parts.append("$")
    return re.compile("".join(parts)), has_slash


def glob_matches(rel: str, regex: re.Pattern[str], has_slash: bool) -> bool:
    if has_slash:
        return regex.match(rel) is not None
    basename = rel.rsplit("/", 1)[-1]
    return regex.match(rel) is not None or regex.match(basename) is not None


def walk_glob(base: Path, pattern: str) -> list[str]:
    regex, has_slash = compile_glob_pattern(pattern)
    matches: list[str] = []
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in IGNORED_DIRS]
        for filename in files:
            full = Path(root) / filename
            rel = full.relative_to(base).as_posix()
            if glob_matches(rel, regex, has_slash):
                matches.append(rel)
                if len(matches) >= MAX_GLOB_RESULTS:
                    break
        if len(matches) >= MAX_GLOB_RESULTS:
            break
    matches.sort()
    return matches


def python_grep(target: Path, regex: re.Pattern[str], *, max_read_bytes: int) -> list[str]:
    hits: list[str] = []
    if target.is_file():
        candidate_files = [target]
    else:
        candidate_files = []
        for root, dirs, files in os.walk(target):
            dirs[:] = [d for d in dirs if d not in IGNORED_DIRS]
            for filename in files:
                candidate_files.append(Path(root) / filename)
    for file_path in candidate_files:
        if not file_path.is_file():
            continue
        try:
            with file_path.open("rb") as stream:
                raw = stream.read(max_read_bytes)
        except OSError:
            continue
        content = raw.decode("utf-8", errors="ignore")
        for idx, line in enumerate(content.splitlines(), start=1):
            if regex.search(line):
                hits.append(f"{file_path}:{idx}:{line}")
                if len(hits) >= MAX_GREP_RESULTS:
                    break
        if len(hits) >= MAX_GREP_RESULTS:
            break
    return hits
