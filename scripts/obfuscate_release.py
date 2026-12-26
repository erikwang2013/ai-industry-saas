#!/usr/bin/env python3
# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Build an obfuscated release copy of the ``app`` package.

The source tree stays readable and testable; this script writes a separate
distribution under ``dist/obfuscated`` (gitignored) that contains:

- AST round-trip stripped of comments and docstrings.
- Scope-aware local-variable renaming (parameters, module API names, imports
  and nested function names are preserved so external contracts keep working).
- Bytecode-only output (``.pyc`` files, no ``.py`` sources) with a visible
  copyright dunder and a zero-width hidden watermark string in every module.
- Non-Python assets (``console_templates`` etc.) copied verbatim.

Usage:
    python scripts/obfuscate_release.py --out dist/obfuscated
    python scripts/obfuscate_release.py --out dist/obfuscated --pyarmor

When ``--pyarmor`` is given and the ``pyarmor`` CLI is installed, PyArmor is
used for the app package instead of the built-in AST pipeline.
"""
from __future__ import annotations

import argparse
import ast
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COPYRIGHT_TEXT = "Copyright (c) 2026 erik - https://erik.xyz"
WATERMARK_URL = "https://erik.xyz"
ZERO, ONE, SEP = "\u200b", "\u200c", "\u2063"
DYNAMIC_NAMES = {"locals", "globals", "vars", "eval", "exec", "compile"}


def encode_watermark(text: str = WATERMARK_URL) -> str:
    bits = "".join(f"{byte:08b}" for byte in text.encode("utf-8"))
    return SEP + "".join(ONE if bit == "1" else ZERO for bit in bits) + SEP


WATERMARK = encode_watermark()


# ---------------------------------------------------------------------------
# AST helpers
# ---------------------------------------------------------------------------

def strip_docstrings(tree: ast.AST) -> None:
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                body.pop(0)
                if not body:
                    body.append(ast.Pass())


def _has_unsupported_construct(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Match):
            return True
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in DYNAMIC_NAMES):
            return True
    return False


def _arg_names(args: ast.arguments) -> set[str]:
    names = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    if args.vararg:
        names.add(args.vararg.arg)
    if args.kwarg:
        names.add(args.kwarg.arg)
    return names


def _target_names(target: ast.AST) -> set[str]:
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        names: set[str] = set()
        for elt in target.elts:
            names |= _target_names(elt)
        return names
    if isinstance(target, ast.Starred):
        return _target_names(target.value)
    return set()


def _collect_locals(body_nodes: list[ast.stmt]):
    """Collect names bound in one function scope.

    Returns ``(shadow_names, candidates, global_names, nonlocal_names)``:
    - ``shadow_names``: every name that shadows an enclosing binding.
    - ``candidates``: simple assigned locals eligible for renaming.
    - ``global_names`` / ``nonlocal_names``: declarations that need special care.
    """
    assigned: set[str] = set()
    imports: set[str] = set()
    defs: set[str] = set()
    comp_targets: set[str] = set()
    global_names: set[str] = set()
    nonlocal_names: set[str] = set()

    def visit(node: ast.AST) -> None:
        nonlocal assigned, imports, defs, comp_targets, global_names, nonlocal_names
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defs.add(node.name)
            return  # nested scope; its own handler recurses separately
        if isinstance(node, ast.Lambda):
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.asname or alias.name.split(".")[0])
            return
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    imports.add(alias.asname or alias.name)
            return
        if isinstance(node, ast.Global):
            global_names.update(node.names)
            return
        if isinstance(node, ast.Nonlocal):
            nonlocal_names.update(node.names)
            return
        if isinstance(node, ast.Assign):
            for target in node.targets:
                assigned |= _target_names(target)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            assigned |= _target_names(node.target)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            assigned |= _target_names(node.target)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    assigned |= _target_names(item.optional_vars)
        elif isinstance(node, ast.ExceptHandler):
            if node.name:
                assigned.add(node.name)
        elif isinstance(node, ast.NamedExpr):
            assigned |= _target_names(node.target)
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            for gen in node.generators:
                comp_targets |= _target_names(gen.target)
        for child in ast.iter_child_nodes(node):
            visit(child)

    for stmt in body_nodes:
        visit(stmt)
    shadow = (assigned | imports | defs | comp_targets | global_names) - nonlocal_names
    candidates = assigned - imports - defs - comp_targets - global_names - nonlocal_names
    return shadow, candidates, global_names, nonlocal_names


def _reserved_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.alias):
            names.add(node.asname or node.name.split(".")[0])
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
    names.update(DYNAMIC_NAMES)
    return names


class _LocalRenamer:
    """Scope-aware local-variable renamer that preserves public signatures."""

    def __init__(self, tree: ast.Module) -> None:
        self.reserved = _reserved_names(tree)
        self.counter = 0

    def _fresh(self) -> str:
        while True:
            name = f"_v{self.counter}"
            self.counter += 1
            if name not in self.reserved:
                self.reserved.add(name)
                return name

    def run(self, tree: ast.Module) -> ast.Module:
        for stmt in tree.body:
            self._visit(stmt, {})
        return tree

    # -- scope entry points ----------------------------------------------
    def _handle_function(self, node, outer: dict[str, str]) -> None:
        # Decorators and default values run in the enclosing scope.
        for dec in node.decorator_list:
            self._visit(dec, outer)
        self._visit_defaults(node.args, outer)
        shadow, candidates, global_names, _nonlocal = _collect_locals(node.body)
        params = _arg_names(node.args)
        shadow = shadow | params
        candidates = candidates - params
        inherited = {k: v for k, v in outer.items()
                     if k not in shadow and k not in global_names}
        mapping = dict(inherited)
        for name in sorted(candidates):
            if name.startswith("__"):
                continue
            mapping[name] = self._fresh()
        for stmt in node.body:
            self._visit(stmt, mapping)

    def _handle_class(self, node: ast.ClassDef, outer: dict[str, str]) -> None:
        for dec in node.decorator_list:
            self._visit(dec, outer)
        for base in node.bases:
            self._visit(base, outer)
        for kw in node.keywords:
            self._visit(kw.value, outer)
        shadow, _candidates, global_names, _nonlocal = _collect_locals(node.body)
        inner = {k: v for k, v in outer.items()
                 if k not in shadow and k not in global_names}
        for stmt in node.body:
            self._visit(stmt, inner)

    def _handle_lambda(self, node: ast.Lambda, outer: dict[str, str]) -> None:
        self._visit_defaults(node.args, outer)
        params = _arg_names(node.args)
        walrus = {
            n.target.id for n in ast.walk(node.body)
            if isinstance(n, ast.NamedExpr) and isinstance(n.target, ast.Name)
        }
        inner = {k: v for k, v in outer.items() if k not in params | walrus}
        self._visit(node.body, inner)

    def _handle_comprehension(self, node, outer: dict[str, str]) -> None:
        targets: set[str] = set()
        for gen in node.generators:
            targets |= _target_names(gen.target)
        inner = {k: v for k, v in outer.items() if k not in targets}
        for index, gen in enumerate(node.generators):
            self._visit(gen.iter, outer if index == 0 else inner)
            for cond in gen.ifs:
                self._visit(cond, inner)
        if isinstance(node, ast.DictComp):
            self._visit(node.key, inner)
            self._visit(node.value, inner)
        else:
            self._visit(node.elt, inner)

    def _visit_defaults(self, args: ast.arguments, mapping: dict[str, str]) -> None:
        for default in args.defaults:
            self._visit(default, mapping)
        for default in args.kw_defaults:
            if default is not None:
                self._visit(default, mapping)

    # -- generic traversal -----------------------------------------------
    def _visit(self, node, mapping: dict[str, str]) -> None:
        if node is None:
            return
        if isinstance(node, ast.Name):
            if node.id in mapping:
                node.id = mapping[node.id]
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._handle_function(node, mapping)
            return
        if isinstance(node, ast.ClassDef):
            self._handle_class(node, mapping)
            return
        if isinstance(node, ast.Lambda):
            self._handle_lambda(node, mapping)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            self._handle_comprehension(node, mapping)
            return
        if isinstance(node, ast.ExceptHandler):
            if node.type is not None:
                self._visit(node.type, mapping)
            if node.name and node.name in mapping:
                node.name = mapping[node.name]
            for stmt in node.body:
                self._visit(stmt, mapping)
            return
        if isinstance(node, ast.Nonlocal):
            node.names = [mapping.get(name, name) for name in node.names]
            return
        if isinstance(node, (ast.Global, ast.Import, ast.ImportFrom, ast.arg)):
            return
        for field, value in ast.iter_fields(node):
            if field in ("annotation", "returns", "type_comment"):
                continue
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, ast.AST):
                        self._visit(item, mapping)
            elif isinstance(value, ast.AST):
                self._visit(value, mapping)


def obfuscate_source(source: str, filename: str = "<module>") -> str:
    tree = ast.parse(source, filename=filename)
    strip_docstrings(tree)
    if not _has_unsupported_construct(tree):
        _LocalRenamer(tree).run(tree)
    ast.fix_missing_locations(tree)
    out = ast.unparse(tree)
    out += (
        f'\n__copyright__ = "{COPYRIGHT_TEXT}"\n'
        f'__watermark__ = "{WATERMARK}"\n'
    )
    return out


# ---------------------------------------------------------------------------
# Build pipeline
# ---------------------------------------------------------------------------

def _compile_module(source_text: str, display_name: str, target_pyc: Path) -> None:
    target_pyc.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False,
                                     encoding="utf-8") as handle:
        handle.write(source_text)
        tmp_path = handle.name
    try:
        py_compile.compile(
            tmp_path, cfile=str(target_pyc), dfile=display_name,
            doraise=True, optimize=0,
            invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
        )
    finally:
        os.unlink(tmp_path)


def build(source_root: Path, out_dir: Path, *, pyarmor: bool = False) -> dict[str, int]:
    app_dir = source_root / "app"
    if not app_dir.is_dir():
        raise SystemExit(f"app package not found under {source_root}")
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)

    if pyarmor and shutil.which("pyarmor"):
        result = subprocess.run(
            ["pyarmor", "gen", "-O", str(out_dir), str(app_dir)],
            cwd=str(source_root), check=False,
        )
        if result.returncode == 0:
            (out_dir / "COPYRIGHT.txt").write_text(
                f"{COPYRIGHT_TEXT}\n{WATERMARK}\n", encoding="utf-8",
            )
            return {"pyarmor": 1}
        print("pyarmor failed; falling back to built-in pipeline", file=sys.stderr)

    if pyarmor:
        print("pyarmor CLI not found; using built-in AST + bytecode pipeline", file=sys.stderr)

    compiled = copied = 0
    for path in sorted(app_dir.rglob("*")):
        if path.is_dir() or "__pycache__" in path.parts:
            continue
        rel = path.relative_to(source_root)
        target = out_dir / rel
        if path.suffix == ".py":
            source = path.read_text(encoding="utf-8")
            obfuscated = obfuscate_source(source, str(rel))
            _compile_module(obfuscated, str(rel), target.with_suffix(".pyc"))
            compiled += 1
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            copied += 1

    (out_dir / "COPYRIGHT.txt").write_text(
        f"{COPYRIGHT_TEXT}\n{WATERMARK}\n"
        "Generated by scripts/obfuscate_release.py (AST minify + local rename + bytecode only).\n",
        encoding="utf-8",
    )
    return {"compiled": compiled, "copied": copied}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=ROOT)
    parser.add_argument("--out", type=Path, default=ROOT / "dist" / "obfuscated")
    parser.add_argument("--pyarmor", action="store_true",
                        help="use PyArmor when the CLI is installed")
    args = parser.parse_args()
    stats = build(args.source_root.resolve(), args.out.resolve(), pyarmor=args.pyarmor)
    print(f"obfuscated release built at {args.out}: {stats}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
