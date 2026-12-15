"""Unified CLI entrypoint for agent-guardrails."""

from __future__ import annotations

import argparse

from . import (
    ceo_inbox,
    chat_badges,
    post_edit_lint,
    quota_guard,
    repo_lock,
    safety_gate,
)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="agent-guardrails suite CLI")
    sub = ap.add_subparsers(dest="tool", required=True)
    for name in ("safety-gate", "quota-guard", "repo-lock", "chat-badges", "ceo-inbox", "post-edit-lint"):
        sub.add_parser(name, add_help=False)

    ns, rest = ap.parse_known_args(argv)
    if ns.tool == "safety-gate":
        return safety_gate.main()
    if ns.tool == "quota-guard":
        return quota_guard.main()
    if ns.tool == "repo-lock":
        return repo_lock.main(rest)
    if ns.tool == "chat-badges":
        return chat_badges.main(rest)
    if ns.tool == "ceo-inbox":
        return ceo_inbox.main(rest)
    if ns.tool == "post-edit-lint":
        return post_edit_lint.main()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
