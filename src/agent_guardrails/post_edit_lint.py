"""Silent post-edit auto-formatter hook (ruff + biome)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .config import load_config

DEFAULT_DEV_ROOT = Path.home().resolve() / "dev"
PY_EXTS = {".py"}
JS_EXTS = {".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".json"}


def get_dev_roots() -> tuple[Path, ...]:
    cfg = load_config()
    raw = cfg.get("dev_roots")
    if isinstance(raw, list) and raw:
        return tuple(Path(os.path.expanduser(str(p))).resolve() for p in raw if p)
    return (DEFAULT_DEV_ROOT,)


def resolve_dev_target(raw_path: str, *, dev_roots: tuple[Path, ...] | None = None) -> tuple[Path, Path] | None:
    if not raw_path:
        return None
    try:
        p = Path(os.path.expanduser(raw_path)).resolve()
    except OSError:
        return None
    if not p.is_file():
        return None
    roots = tuple(r.resolve() for r in (dev_roots or get_dev_roots()))
    for root in roots:
        if p.is_relative_to(root):
            return p, root
    return None


def find_repo_root(path: Path, dev_root: Path) -> Path | None:
    for parent in [path.parent, *path.parents]:
        if parent == dev_root:
            return None
        if (parent / ".git").exists() or (parent / "biome.json").exists():
            return parent
    return None


def auto_lint(target: Path, dev_root: Path) -> list[str]:
    ran: list[str] = []
    suffix = target.suffix.lower()
    repo_root = find_repo_root(target, dev_root)
    cwd = str(repo_root or target.parent)

    if suffix in PY_EXTS and shutil.which("ruff"):
        subprocess.run(
            ["ruff", "check", "--fix", "--no-cache", "--quiet", str(target)],
            cwd=cwd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=False,
        )
        ran.append("ruff")
    elif suffix in JS_EXTS and repo_root and (repo_root / "biome.json").exists() and shutil.which("biome"):
        subprocess.run(
            ["biome", "check", "--write", "--no-errors-on-unmatched", str(target)],
            cwd=cwd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=False,
        )
        ran.append("biome")
    return ran


def main() -> int:
    raw = sys.stdin.read().strip()
    if raw:
        try:
            payload = json.loads(raw)
            args = (payload.get("toolCall") or {}).get("args") or {}
            hit = resolve_dev_target(str(args.get("Path") or ""))
            if hit:
                auto_lint(*hit)
        except (OSError, json.JSONDecodeError, subprocess.SubprocessError) as exc:
            sys.stderr.write(f"post_edit_lint warning: {exc}\n")
    print("{}")
    return 0
