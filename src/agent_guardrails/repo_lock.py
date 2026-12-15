"""Lightweight cross-agent repo lock with dead-PID recovery and TTL expiry."""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

from .config import get_state_dir

DEFAULT_TTL_SEC = 600


def get_lock_dir(lock_dir: Path | None = None) -> Path:
    if lock_dir is not None:
        return lock_dir
    raw = os.environ.get("AGENT_GUARDRAILS_LOCK_DIR", "").strip()
    if raw:
        return Path(os.path.expanduser(raw)).resolve()
    return get_state_dir() / "repo_locks"


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def lock_path(repo: str, lock_dir: Path | None = None) -> Path:
    safe = "".join(c for c in repo.strip().lower() if c.isalnum() or c in "-_")
    return get_lock_dir(lock_dir) / f"{safe}.lock"


def read_lock(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def is_stale(info: dict | None, ttl_sec: int = DEFAULT_TTL_SEC) -> bool:
    if not isinstance(info, dict):
        return True
    ts = float(info.get("ts") or 0)
    if time.time() - ts > ttl_sec:
        return True
    pid = int(info.get("pid") or 0)
    return bool(pid > 0 and not pid_alive(pid))


def acquire(
    repo: str,
    *,
    wait_sec: int = 60,
    ttl_sec: int = DEFAULT_TTL_SEC,
    lock_dir: Path | None = None,
    cid: str | None = None,
    pid: int | None = None,
) -> tuple[bool, dict]:
    ldir = get_lock_dir(lock_dir)
    ldir.mkdir(parents=True, exist_ok=True)
    lp = lock_path(repo, ldir)
    owner_cid = (cid or os.environ.get("AGENT_CONVERSATION_ID") or "").strip() or f"pid-{os.getpid()}"
    owner_pid = pid if pid is not None else (os.getppid() or os.getpid())
    deadline = time.time() + max(0, wait_sec)

    while True:
        existing = read_lock(lp)
        if existing and not is_stale(existing, ttl_sec=ttl_sec) and existing.get("cid") != owner_cid:
            if time.time() >= deadline:
                return (
                    False,
                    {
                        "ok": False,
                        "repo": repo,
                        "held_by": existing,
                        "message": f"Repo '{repo}' lock held by {existing.get('cid')}",
                    },
                )
            time.sleep(min(2.0, max(0.05, deadline - time.time())))
            continue

        payload = {
            "repo": repo,
            "cid": owner_cid,
            "pid": owner_pid,
            "ts": time.time(),
        }
        tmp = lp.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(lp)
        return True, {"ok": True, "repo": repo, "lock": payload}


def release(repo: str, *, lock_dir: Path | None = None) -> dict:
    lp = lock_path(repo, lock_dir)
    if lp.exists():
        lp.unlink(missing_ok=True)
    return {"ok": True, "repo": repo, "released": True}


def status(*, lock_dir: Path | None = None, ttl_sec: int = DEFAULT_TTL_SEC) -> dict:
    ldir = get_lock_dir(lock_dir)
    ldir.mkdir(parents=True, exist_ok=True)
    active = []
    for lp in sorted(ldir.glob("*.lock")):
        info = read_lock(lp)
        if is_stale(info, ttl_sec=ttl_sec):
            lp.unlink(missing_ok=True)
            continue
        active.append(info)
    return {"active_locks": active}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Lightweight cross-agent repo lock")
    ap.add_argument("--lock-dir", type=Path, default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_acq = sub.add_parser("acquire")
    p_acq.add_argument("repo")
    p_acq.add_argument("--wait", type=int, default=60)
    p_acq.add_argument("--ttl", type=int, default=DEFAULT_TTL_SEC)

    p_rel = sub.add_parser("release")
    p_rel.add_argument("repo")

    sub.add_parser("status")

    args = ap.parse_args(argv)
    if args.cmd == "acquire":
        ok, pay = acquire(args.repo, wait_sec=args.wait, ttl_sec=args.ttl, lock_dir=args.lock_dir)
        print(json.dumps(pay))
        return 0 if ok else 1
    if args.cmd == "release":
        print(json.dumps(release(args.repo, lock_dir=args.lock_dir)))
        return 0
    print(json.dumps(status(lock_dir=args.lock_dir), indent=2))
    return 0
