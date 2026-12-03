#!/usr/bin/env python3
"""Progressive Python static checks (zero-dep AST baseline + optional cached ruff)."""
from __future__ import annotations

import argparse
import ast
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TARGETS = ("src/web_operation_agent",)


def _mutable_default(node: ast.expr) -> bool:
    return isinstance(node, (ast.List, ast.Dict, ast.Set))


def _check_ast_file(path: Path) -> list[str]:
    issues: list[str] = []
    rel = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(rel))
    except SyntaxError as exc:
        return [f"{rel}:{exc.lineno}: syntax error: {exc.msg}"]
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            issues.append(f"{rel}:{node.lineno}: bare except clause (catch a concrete exception)")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for default in (*node.args.defaults, *node.args.kw_defaults):
                if default is not None and _mutable_default(default):
                    issues.append(f"{rel}:{node.lineno}: mutable default argument in {node.name}()")
        elif isinstance(node, ast.Assert) and isinstance(node.test, ast.Tuple) and node.test.elts:
            issues.append(f"{rel}:{node.lineno}: assert on non-empty tuple is always true")
        elif isinstance(node, ast.Dict):
            seen_keys: set[tuple[type, object]] = set()
            for key in node.keys:
                if isinstance(key, ast.Constant):
                    sig = (type(key.value), key.value)
                    if sig in seen_keys:
                        issues.append(f"{rel}:{key.lineno}: duplicate literal dict key {key.value!r}")
                    seen_keys.add(sig)
    return issues


def _collect_py_files(targets: list[str]) -> list[Path]:
    files: list[Path] = []
    for raw in targets:
        p = Path(raw)
        if not p.is_absolute():
            p = ROOT / p
        if p.is_file() and p.suffix == ".py":
            files.append(p)
        elif p.is_dir():
            for child in sorted(p.rglob("*.py")):
                if "__pycache__" not in child.parts:
                    files.append(child)
    return sorted(set(files))


def _find_ruff_cmd() -> list[str] | None:
    ruff = shutil.which("ruff")
    if ruff:
        return [ruff, "check"]
    uvx = shutil.which("uvx")
    if uvx:
        probe = subprocess.run(
            [uvx, "--offline", "ruff", "--version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if probe.returncode == 0:
            return [uvx, "--offline", "ruff", "check"]
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run zero-dep AST and optional ruff static checks.")
    parser.add_argument("paths", nargs="*", help="Files or directories to check (default: core package).")
    parser.add_argument("--strict-tools", action="store_true", help="Fail if ruff is not available locally.")
    parser.add_argument("--jobs", type=int, default=1, help="Accepted for check.py runner compatibility.")
    args = parser.parse_args(argv)

    targets = args.paths or list(DEFAULT_TARGETS)
    py_files = _collect_py_files(targets)
    if not py_files:
        print("python static checks: 0 python files")
        return 0

    ast_issues: list[str] = []
    for path in py_files:
        ast_issues.extend(_check_ast_file(path))
    if ast_issues:
        for line in ast_issues:
            print(line, file=sys.stderr)
        print(f"python static checks: FAILED ({len(ast_issues)} AST issues)", file=sys.stderr)
        return 1

    ruff_cmd = _find_ruff_cmd()
    if ruff_cmd is None:
        if args.strict_tools:
            print("python static checks: FAILED (ruff is unavailable locally)", file=sys.stderr)
            return 1
        print(f"python static checks: {len(py_files)} files passed AST baseline (ruff not cached locally)")
        return 0

    rel_targets = [str(p.relative_to(ROOT) if p.is_relative_to(ROOT) else p) for p in py_files]
    result = subprocess.run([*ruff_cmd, *rel_targets], cwd=ROOT, check=False)
    if result.returncode != 0:
        return result.returncode
    print(f"python static checks: {len(py_files)} files passed AST + ruff")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
