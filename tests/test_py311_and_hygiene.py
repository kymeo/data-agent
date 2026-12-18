"""Repository-wide Python 3.11 syntax compatibility and text hygiene checks."""

from __future__ import annotations

import ast
import io
from pathlib import Path
import re
import subprocess
import tokenize

REPO_ROOT = Path(__file__).resolve().parents[1]

# Build markers dynamically so this file never contains literal local absolute paths.
_ABS_PATH_PREFIXES: tuple[str, ...] = (
    chr(47) + "Users" + chr(47),
    chr(47) + "home" + chr(47),
    "C:" + chr(92),
    "c:" + chr(92),
)
_WIN_DRIVE_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:" + chr(92) + chr(92) + r"(?![nrtbfv0'\"])"
)
_EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "build",
        "dist",
        "logs",
        "out",
        "tmp",
        ".tmp",
        "artifacts",
    }
)


def find_py311_incompatibilities(source: str, filename: str = "<string>") -> list[str]:
    """Detect Python 3.12+ syntax (PEP 695 & PEP 701) even when running on Python 3.12."""
    errors: list[str] = []
    try:
        ast.parse(source, filename=filename, feature_version=(3, 11))
    except SyntaxError as exc:
        errors.append(f"{filename}:{exc.lineno}: {exc.msg}")
        return errors

    # On Python 3.12+, ast.parse(feature_version=(3, 11)) still accepts PEP 701 f-string
    # features handled by the tokenizer; scan FSTRING tokens explicitly.
    if hasattr(tokenize, "FSTRING_START"):
        # Each stack frame: [quote_delim, brace_depth, bracket_depth, in_format_spec]
        stack: list[list[object]] = []
        prev_tok: tokenize.TokenInfo | None = None
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            ttype = tok.type
            tstr = tok.string
            if ttype == tokenize.FSTRING_START:
                delim = tstr.lstrip("fFrRuUbB")
                for outer_delim, outer_brace, _, _ in stack:
                    if isinstance(outer_brace, int) and outer_brace > 0 and isinstance(outer_delim, str):
                        if outer_delim in ('"', "'") and outer_delim in delim:
                            errors.append(
                                f"{filename}:{tok.start[0]}: PEP 701 same-quote nested f-string ({delim})"
                            )
                        elif outer_delim in ('"""', "'''") and outer_delim == delim:
                            errors.append(
                                f"{filename}:{tok.start[0]}: PEP 701 same-quote nested triple f-string ({delim})"
                            )
                stack.append([delim, 0, 0, False])
            elif ttype == tokenize.FSTRING_END:
                if stack:
                    stack.pop()
            elif stack:
                top = stack[-1]
                quote_delim = str(top[0])
                brace_depth = int(top[1])
                bracket_depth = int(top[2])
                in_format_spec = bool(top[3])

                if ttype == tokenize.FSTRING_MIDDLE:
                    pass
                elif ttype == tokenize.OP and tstr == "{":
                    top[1] = brace_depth + 1
                elif ttype == tokenize.OP and tstr == "}":
                    new_brace = max(brace_depth - 1, 0)
                    top[1] = new_brace
                    if new_brace == 0:
                        top[3] = False
                elif brace_depth > 0:
                    if ttype == tokenize.OP and tstr in ("(", "["):
                        top[2] = bracket_depth + 1
                    elif ttype == tokenize.OP and tstr in (")", "]"):
                        top[2] = max(bracket_depth - 1, 0)
                    elif ttype == tokenize.OP and tstr == ":" and brace_depth == 1 and bracket_depth == 0:
                        top[3] = True
                    elif (brace_depth == 1 and not in_format_spec) or brace_depth > 1:
                        if chr(92) in tstr:
                            errors.append(
                                f"{filename}:{tok.start[0]}: PEP 701 backslash in f-string expression: {tstr!r}"
                            )
                        if ttype == tokenize.COMMENT:
                            errors.append(
                                f"{filename}:{tok.start[0]}: PEP 701 comment in f-string expression"
                            )
                        if ttype in (tokenize.NL, tokenize.NEWLINE) and quote_delim in ('"', "'"):
                            errors.append(
                                f"{filename}:{tok.start[0]}: PEP 701 newline in single-quoted f-string expression"
                            )
                        if ttype == tokenize.STRING:
                            for outer_delim, outer_brace, _, _ in stack:
                                if (
                                    isinstance(outer_brace, int)
                                    and outer_brace > 0
                                    and isinstance(outer_delim, str)
                                    and outer_delim in tstr
                                ):
                                    errors.append(
                                        f"{filename}:{tok.start[0]}: PEP 701 quote reuse in f-string expression: {tstr!r}"
                                    )
                        if prev_tok is not None and prev_tok.end[0] == tok.start[0]:
                            between = tok.line[prev_tok.end[1] : tok.start[1]]
                            if chr(92) in between:
                                errors.append(
                                    f"{filename}:{tok.start[0]}: PEP 701 backslash in f-string expression"
                                )
            prev_tok = tok
    return errors


def _iter_repo_text_files() -> list[Path]:
    """List tracked + non-ignored repo files (falls back to directory walk if git unavailable)."""
    try:
        out = subprocess.check_output(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=REPO_ROOT,
            text=True,
        )
        paths = [REPO_ROOT / line for line in out.splitlines() if line.strip()]
        return sorted(p for p in paths if p.is_file())
    except (OSError, subprocess.CalledProcessError):
        results: list[Path] = []
        for path in REPO_ROOT.rglob("*"):
            if not path.is_file():
                continue
            rel_parts = path.relative_to(REPO_ROOT).parts
            if any(part in _EXCLUDED_DIRS or part.endswith(".egg-info") for part in rel_parts):
                continue
            if path.name.startswith(".env") and path.name != ".env.example":
                continue
            if path.suffix in (".sqlite", ".sqlite3", ".db", ".pyc", ".pyo"):
                continue
            results.append(path)
        return sorted(results)


def test_py311_detector_catches_pep701_and_pep695_and_allows_valid_311() -> None:
    # Negative cases (Python 3.12+ only)
    assert find_py311_incompatibilities('x = f"{"hello"}"\n', "pep701_quote.py")
    assert find_py311_incompatibilities('a = "x"\nx = f"{a.replace(\'a\', \'\\n\')}"\n', "pep701_bslash.py")
    assert find_py311_incompatibilities("type Alias = int\n", "pep695_alias.py")
    assert find_py311_incompatibilities("def fn[T](x: T) -> T:\n    return x\n", "pep695_generic.py")

    # Positive cases (valid Python 3.11)
    assert find_py311_incompatibilities("x = f\"{'ok'}\"\n", "valid_diff_quote.py") == []
    assert find_py311_incompatibilities('x = f"""{"ok"}"""\n', "valid_triple.py") == []
    assert find_py311_incompatibilities('a = "hello"\nx = f"{a[1:3]}:{len(a):02d}"\n', "valid_slice_fmt.py") == []
    assert find_py311_incompatibilities("x = f\"{ {1: 'a'} }\"\n", "valid_dict.py") == []


def test_all_src_and_tests_python_files_are_py311_compatible() -> None:
    violations: list[str] = []
    py_files: list[Path] = []
    for folder in ("src", "tests"):
        py_files.extend(sorted((REPO_ROOT / folder).rglob("*.py")))
    assert py_files, "Expected Python files under src/ and tests/"
    for path in py_files:
        rel = path.relative_to(REPO_ROOT).as_posix()
        violations.extend(find_py311_incompatibilities(path.read_text(encoding="utf-8"), rel))
    assert violations == [], "Python 3.11 incompatibilities found:\n" + "\n".join(violations)


def test_repo_text_files_utf8_no_bom_lf_only_and_no_local_abs_paths() -> None:
    bom_files: list[str] = []
    cr_files: list[str] = []
    non_utf8_files: list[str] = []
    abs_path_hits: list[str] = []

    files = _iter_repo_text_files()
    assert files, "Expected repository files to scan"

    for path in files:
        raw = path.read_bytes()
        if b"\x00" in raw:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        if raw.startswith(b"\xef\xbb\xbf"):
            bom_files.append(rel)
        if b"\r" in raw:
            cr_files.append(rel)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            non_utf8_files.append(rel)
            continue
        for marker in _ABS_PATH_PREFIXES:
            if marker in text:
                abs_path_hits.append(f"{rel}: contains forbidden path marker")
        if _WIN_DRIVE_RE.search(text):
            abs_path_hits.append(f"{rel}: contains Windows drive-letter path")

    assert bom_files == [], f"UTF-8 BOM found in: {bom_files}"
    assert cr_files == [], f"CR/CRLF line endings found in: {cr_files}"
    assert non_utf8_files == [], f"Non-UTF-8 files found: {non_utf8_files}"
    assert abs_path_hits == [], "Local absolute paths found:\n" + "\n".join(abs_path_hits)


def test_github_ci_workflow_matrix_and_hygiene_gates() -> None:
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    assert ci_path.is_file(), "Missing .github/workflows/ci.yml"
    text = ci_path.read_text(encoding="utf-8")
    assert '"3.11"' in text and '"3.12"' in text
    assert "astral-sh/setup-uv" in text
    assert "uv sync --python ${{ matrix.python-version }} --frozen" in text
    assert "uv run pytest -ra" in text
    assert "git diff --exit-code -- contracts/" in text
    assert "contracts/" in text
    assert "kmode" not in text
