#!/usr/bin/env python3
# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Alembic migration chain guard: static AST validation without importing migrations.

Checks that revisions are unique, ``down_revision`` forms a single acyclic chain
(one parent, one child, one root, one head), and optionally matches an expected head.

Usage:
    python scripts/migration_guard.py check [--dir alembic/versions] [--expected-head REV]
"""
from __future__ import annotations

import argparse
import ast
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_VERSIONS_DIR = ROOT / "alembic" / "versions"


class MigrationError(Exception):
    """Raised when the migration chain is invalid."""


@dataclass(frozen=True)
class Migration:
    revision: str
    down_revision: str | None
    path: Path


@dataclass(frozen=True)
class Chain:
    order: list[str]
    head: str


def _parse_file(path: Path) -> Migration:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        raise MigrationError(f"{path}: 无法解析迁移文件: {exc}") from exc
    values: dict[str, object] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id in ("revision", "down_revision"):
                try:
                    values[target.id] = ast.literal_eval(node.value)
                except (ValueError, SyntaxError) as exc:
                    raise MigrationError(f"{path}: {target.id} 必须是静态字面量: {exc}") from exc
    if "revision" not in values:
        raise MigrationError(f"{path}: 缺少 revision 定义")
    revision = values["revision"]
    if not isinstance(revision, str) or not revision.strip():
        raise MigrationError(f"{path}: revision 必须是非空字符串")
    down = values.get("down_revision")
    if isinstance(down, (tuple, list)):
        if not down:
            down = None
        elif len(down) == 1:
            down = down[0]
        else:
            raise MigrationError(f"{path}: 存在多父节点合并迁移 (merge revision) down_revision={down!r}，要求单链历史")
    if down is not None and (not isinstance(down, str) or not down.strip()):
        raise MigrationError(f"{path}: down_revision 必须是非空字符串或 None")
    return Migration(revision=revision, down_revision=down, path=path)


def collect(versions_dir: Path) -> list[Migration]:
    if not versions_dir.is_dir():
        raise MigrationError(f"versions 目录不存在: {versions_dir}")
    files = sorted(p for p in versions_dir.glob("*.py") if p.name != "__init__.py")
    if not files:
        raise MigrationError(f"未找到迁移文件: {versions_dir}")
    errors: list[str] = []
    migrations: list[Migration] = []
    for path in files:
        try:
            migrations.append(_parse_file(path))
        except MigrationError as exc:
            errors.append(str(exc))
    if errors:
        raise MigrationError("\n".join(errors))
    return migrations


def analyze(migrations: list[Migration]) -> Chain:
    errors: list[str] = []
    revisions: dict[str, Migration] = {}
    for item in migrations:
        if item.revision in revisions:
            errors.append(
                f"重复 revision (duplicate revision) {item.revision!r}: "
                f"{revisions[item.revision].path.name} 与 {item.path.name}"
            )
            continue
        revisions[item.revision] = item
    if not revisions:
        raise MigrationError("未找到任何迁移 revision")

    for rev, item in revisions.items():
        if item.down_revision is not None and item.down_revision not in revisions:
            errors.append(f"断链 (broken chain): revision {rev!r} 的 down_revision {item.down_revision!r} 不存在")

    state: dict[str, int] = {}
    stack: list[str] = []
    has_cycle = False

    def visit(rev: str) -> None:
        nonlocal has_cycle
        state[rev] = 1
        stack.append(rev)
        parent = revisions[rev].down_revision
        if parent in revisions:
            if state.get(parent) == 1:
                cycle = stack[stack.index(parent):] + [parent]
                errors.append(f"迁移链存在环 (cycle): {' -> '.join(cycle)}")
                has_cycle = True
            elif state.get(parent, 0) == 0:
                visit(parent)
        stack.pop()
        state[rev] = 2

    for rev in revisions:
        if state.get(rev, 0) == 0:
            visit(rev)

    children: dict[str, list[str]] = {}
    for rev, item in revisions.items():
        if item.down_revision in revisions:
            children.setdefault(item.down_revision, []).append(rev)
    for parent, kids in children.items():
        if len(kids) > 1:
            errors.append(f"分叉: revision {parent!r} 存在多个子 revision: {', '.join(sorted(kids))}")

    roots = sorted(rev for rev, item in revisions.items() if item.down_revision is None)
    if len(roots) > 1:
        errors.append(f"存在多个根 revision: {', '.join(roots)}")
    parents = {item.down_revision for item in revisions.values() if item.down_revision is not None}
    heads = sorted(rev for rev in revisions if rev not in parents)
    if not has_cycle:
        if len(heads) == 0:
            errors.append("未找到 head revision")
        elif len(heads) > 1:
            errors.append(f"存在多个 head revision (multiple heads): {', '.join(heads)}")
    if errors:
        raise MigrationError("\n".join(errors))

    head = heads[0]
    order: list[str] = []
    current: str | None = head
    while current is not None:
        order.append(current)
        current = revisions[current].down_revision
    order.reverse()
    return Chain(order=order, head=head)


def check(versions_dir: Path = DEFAULT_VERSIONS_DIR, expected_head: str | None = None) -> Chain:
    chain = analyze(collect(versions_dir))
    if expected_head is not None and chain.head != expected_head:
        raise MigrationError(f"期望 head {expected_head!r}，实际 head {chain.head!r}")
    return chain


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="migration_guard.py",
        description="Alembic 迁移链静态守卫：revision 唯一、down_revision 单链无环、仅一个 head",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    check_cmd = sub.add_parser("check", help="校验 alembic/versions 迁移链")
    check_cmd.add_argument(
        "--dir", default=str(DEFAULT_VERSIONS_DIR), help="alembic versions 目录（默认 alembic/versions）"
    )
    check_cmd.add_argument("--expected-head", default=None, help="期望的唯一 head revision；不一致时失败")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        chain = check(Path(args.dir), expected_head=args.expected_head)
    except MigrationError as exc:
        print(f"migration guard failed:\n{exc}", file=sys.stderr)
        return 1
    print(f"revisions: {len(chain.order)}")
    print(f"head: {chain.head}")
    print(f"chain: {' -> '.join(chain.order)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
