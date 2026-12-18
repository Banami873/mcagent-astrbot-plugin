#!/usr/bin/env python3
"""把 astrbot-plugin 已提交的内容同步到 AstrBot 的 plugins 目录。

设计要点：
- 只同步 git HEAD 里已跟踪的文件（用 git ls-tree 取清单），所以 .venv、.testtmp、
  __pycache__、.git 等不会被带过去；
- 目标目录里多出来的文件会被移除（镜像语义），但仅限目标本身，且目标目录名必须是
  astrbot_plugin_mcagent，父目录名必须是 plugins，防止误删；
- 跳过 __pycache__ 下的 .pyc 清理（AstrBot 运行时会生成，删了也会再生成）。

用法：
    python scripts/sync_to_astrbot.py [--dry-run] [目标 plugins 目录]

目标目录优先级：
    1. 命令行参数
    2. 环境变量 MCAGENT_PLUGIN_SYNC_DIR
    3. E:/Github/Astrbot/data/plugins（若存在）
    4. E:/Githubs/AstrBot/data/plugins（若存在）
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

PLUGIN_DIR_NAME = "astrbot_plugin_mcagent"
DEFAULT_CANDIDATES = [
    Path("E:/Github/Astrbot/data/plugins"),
    Path("E:/Githubs/AstrBot/data/plugins"),
]


def repo_root() -> Path:
    out = subprocess.check_output(
        ["git", "rev-parse", "--show-toplevel"], text=True, encoding="utf-8"
    )
    return Path(out.strip())


def resolve_plugins_dir(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    env = os.environ.get("MCAGENT_PLUGIN_SYNC_DIR", "").strip()
    if env:
        return Path(env)
    for cand in DEFAULT_CANDIDATES:
        if cand.is_dir():
            return cand
    raise SystemExit(
        "找不到 AstrBot 的 plugins 目录，请传入参数或设置 MCAGENT_PLUGIN_SYNC_DIR"
    )


def tracked_files(root: Path) -> list[str]:
    out = subprocess.check_output(
        ["git", "-C", str(root), "ls-tree", "-r", "-z", "--name-only", "HEAD"]
    )
    return [p for p in out.decode("utf-8").split("\0") if p]


def same_content(a: Path, b: Path) -> bool:
    if not b.is_file() or a.stat().st_size != b.stat().st_size:
        return False
    return a.read_bytes() == b.read_bytes()


def sync(root: Path, plugins_dir: Path, dry_run: bool) -> tuple[int, int, int]:
    if not plugins_dir.is_dir():
        raise SystemExit(f"目标 plugins 目录不存在：{plugins_dir}")
    if plugins_dir.name != "plugins":
        raise SystemExit(f"目标父目录名必须是 plugins：{plugins_dir}")
    target = plugins_dir / PLUGIN_DIR_NAME
    if target.exists() and not target.is_dir():
        raise SystemExit(f"目标已存在且不是目录：{target}")

    files = tracked_files(root)
    updated = 0
    unchanged = 0
    for rel in files:
        src = root / rel
        dst = target / rel
        if same_content(src, dst):
            unchanged += 1
            continue
        updated += 1
        if dry_run:
            print(f"  update {rel}")
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    # 清理目标里不在 HEAD 中的旧文件（镜像）
    removed = 0
    wanted = set(files)
    if target.is_dir():
        for path in sorted(target.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(target).as_posix()
            if rel in wanted or "__pycache__" in path.parts:
                continue
            removed += 1
            if dry_run:
                print(f"  remove {rel}")
                continue
            path.unlink()

    if not dry_run:
        target.mkdir(parents=True, exist_ok=True)
    return updated, unchanged, removed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="同步插件到 AstrBot plugins 目录")
    parser.add_argument("plugins_dir", nargs="?", default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    root = repo_root()
    plugins_dir = resolve_plugins_dir(args.plugins_dir)
    updated, unchanged, removed = sync(root, plugins_dir, args.dry_run)
    prefix = "[mcagent-sync]" + (" (dry-run)" if args.dry_run else "")
    print(
        f"{prefix} 已同步到 {plugins_dir / PLUGIN_DIR_NAME}："
        f"更新 {updated}，未变 {unchanged}，移除 {removed}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
