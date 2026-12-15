"""Catastrophic-mistake and Hard Red-Line PreToolUse safety gate."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from pathlib import Path

from .config import load_config

HOME = str(Path.home().resolve())
DEFAULT_PROTECTED_ROOTS = (
    f"{HOME}/data",
    f"{HOME}/archive",
    f"{HOME}/vault-personal",
    f"{HOME}/.ssh",
    f"{HOME}/.aws",
    f"{HOME}/.cloudflared",
)

DANGEROUS_CMD_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\bwrangler\s+d1\s+delete\b"),
        "Destructive Cloudflare D1 database delete requires explicit user confirmation.",
    ),
    (
        re.compile(r"\bwrangler\s+r2\s+object\s+delete\b"),
        "Destructive Cloudflare R2 object delete requires explicit user confirmation.",
    ),
    (
        re.compile(r"\bwrangler\s+secret\s+delete\b"),
        "Destructive Cloudflare secret delete requires explicit user confirmation.",
    ),
    (
        re.compile(r"\bgit\s+push\b.*(--force\b|-f\b|--force-with-lease\b)"),
        "Force git push requires explicit user confirmation.",
    ),
    (
        re.compile(r"\bgit\s+reset\s+--hard\b"),
        "Hard git reset requires explicit user confirmation.",
    ),
    (
        re.compile(
            r"\bgmail\s+mutate\s+(?:send|send-with-attachment|send-draft|reply|forward|trash|delete-draft)\b",
            re.IGNORECASE,
        ),
        "Outbound email send/reply/forward or destructive delete requires explicit user confirmation (create a draft instead).",
    ),
    (
        re.compile(r"\bapi\.resend\.com/emails\b", re.IGNORECASE),
        "Direct ad-hoc Resend email send requires explicit user confirmation.",
    ),
    (
        re.compile(r"\b(?:DROP\s+DATABASE|DROP\s+SCHEMA|TRUNCATE\s+TABLE)\b", re.IGNORECASE),
        "Destructive SQL database/schema drop or table truncate requires explicit user confirmation.",
    ),
    (
        re.compile(
            r"\bdocker\s+(?:volume\s+(?:rm|prune)|system\s+prune\b.*--volumes|compose\s+down\b.*(?:-v\b|--volumes\b))",
            re.IGNORECASE,
        ),
        "Destructive Docker volume deletion requires explicit user confirmation.",
    ),
    (
        re.compile(
            r"(?:method\s*=\s*['\"]DELETE['\"]|-X\s*DELETE\b|--request\s+DELETE\b).*/api/v1/(?:applications|databases|services|servers)\b"
            r"|/api/v1/(?:applications|databases|services|servers)\b.*(?:method\s*=\s*['\"]DELETE['\"]|-X\s*DELETE\b|--request\s+DELETE\b)",
            re.IGNORECASE,
        ),
        "Destructive PaaS API DELETE mutation requires explicit user confirmation.",
    ),
    (
        re.compile(
            r"(?:\bapi\.stripe\.com/v1/(?:prices|refunds|payouts|transfers)\b|\bstripe\s+(?:prices|refunds|payouts)\s+(?:create|update)\b)",
            re.IGNORECASE,
        ),
        "Live Stripe pricing, refund, or payout mutation requires explicit user confirmation.",
    ),
]

CF_DELETE_METHOD_RE = re.compile(
    r"(?:method\s*=\s*['\"]DELETE['\"]|-X\s*DELETE\b|--request\s+DELETE\b)",
    re.IGNORECASE,
)

RM_RF_RE = re.compile(
    r"(^|[;&|\s])rm\s+-[^\s]*r[^\s]*f\b|(^|[;&|\s])rm\s+-[^\s]*f[^\s]*r\b"
)

WRANGLER_CATASTROPHIC_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"(?im)(?:\[\[?\s*durable_objects\b|\"durable_objects\"\s*:)"),
        "Adding Cloudflare Durable Objects (metered billing trap) requires explicit user confirmation.",
    ),
]

WORKER_CODE_CATASTROPHIC_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\.\s*setAlarm\s*\("),
        "Durable Object setAlarm() can create an infinite metered billing loop and requires explicit user confirmation.",
    ),
]


def resolve_protected_roots(extra_roots: tuple[str, ...] | None = None) -> tuple[str, ...]:
    if extra_roots is not None:
        raw = list(extra_roots)
    else:
        cfg = load_config()
        raw = list(cfg.get("protected_paths") or DEFAULT_PROTECTED_ROOTS)
    return tuple(os.path.abspath(os.path.expanduser(str(p))) for p in raw if p)


def is_protected_path(raw_path: str, *, protected_roots: tuple[str, ...] | None = None) -> str | None:
    if not raw_path:
        return None
    expanded = os.path.abspath(os.path.expanduser(raw_path))
    roots = resolve_protected_roots(protected_roots)
    for root in roots:
        if expanded == root or expanded.startswith(root + "/"):
            return root
    return None


def check_catastrophic_rm(cmd: str, *, protected_roots: tuple[str, ...] | None = None) -> str | None:
    if not RM_RF_RE.search(cmd):
        return None
    base_targets = (
        re.compile(r"(?:^|\s)/(?:\s|$|\*)"),
        re.compile(r"(?:^|\s)~(?:/(?:\s|$|\*)|\s|$)"),
        re.compile(rf"(?:^|\s){re.escape(HOME)}(?:/(?:\s|$|\*)|\s|$)"),
    )
    for pat in base_targets:
        if pat.search(cmd):
            return "Catastrophic rm -rf targeting /, ~, or a protected vault requires explicit user confirmation."
    for root in resolve_protected_roots(protected_roots):
        rel = root[len(HOME) :] if root.startswith(HOME + "/") else ""
        pats = [re.compile(rf"(?:^|\s){re.escape(root)}(?:/|\s|$)")]
        if rel:
            pats.append(re.compile(rf"(?:^|\s)~{re.escape(rel)}(?:/|\s|$)"))
        for p in pats:
            if p.search(cmd):
                return f"Catastrophic rm -rf targeting protected directory ({root}) requires explicit user confirmation."
    return None


def check_cloudflare_api_delete(cmd: str) -> str | None:
    if "api.cloudflare.com" not in cmd.lower():
        return None
    if CF_DELETE_METHOD_RE.search(cmd):
        return "Direct Cloudflare API DELETE mutation requires explicit user confirmation."
    return None


def check_metered_file_write(target: str, new_text: str) -> str | None:
    if not target or not new_text:
        return None
    base = os.path.basename(target).lower()
    if base in {"wrangler.toml", "wrangler.json", "wrangler.jsonc"}:
        for pattern, reason in WRANGLER_CATASTROPHIC_PATTERNS:
            if pattern.search(new_text):
                return reason
    if base.endswith((".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx")):
        for pattern, reason in WORKER_CODE_CATASTROPHIC_PATTERNS:
            if pattern.search(new_text):
                return reason
    return None


def evaluate(payload: dict, *, protected_roots: tuple[str, ...] | None = None) -> dict:
    tool_call = payload.get("toolCall") or {}
    name = str(tool_call.get("name") or "")
    args = tool_call.get("args") or {}

    if name == "run_command":
        cmd = str(args.get("CommandLine") or "")
        rm_reason = check_catastrophic_rm(cmd, protected_roots=protected_roots)
        if rm_reason:
            return {"decision": "force_ask", "reason": rm_reason}
        cf_reason = check_cloudflare_api_delete(cmd)
        if cf_reason:
            return {"decision": "force_ask", "reason": cf_reason}
        for pattern, reason in DANGEROUS_CMD_PATTERNS:
            if pattern.search(cmd):
                return {"decision": "force_ask", "reason": reason}
        cfg = load_config()
        for item in cfg.get("blocked_commands") or []:
            if isinstance(item, dict) and item.get("pattern") and re.search(str(item["pattern"]), cmd, re.IGNORECASE):
                return {
                    "decision": "force_ask",
                    "reason": str(item.get("reason") or "Blocked command rule triggered."),
                }
        return {"decision": "allow"}

    if name in {"write_file", "edit_file"}:
        target = str(args.get("Path") or args.get("TargetFile") or "")
        hit = is_protected_path(target, protected_roots=protected_roots)
        if hit:
            return {
                "decision": "force_ask",
                "reason": f"Target path is inside read-only protected directory ({hit}).",
            }
        new_text = str(args.get("Content") or args.get("Replacement") or "")
        metered_reason = check_metered_file_write(target, new_text)
        if metered_reason:
            return {"decision": "force_ask", "reason": metered_reason}
        return {"decision": "allow"}

    if name == "invoke_subagent":
        type_name = str(args.get("TypeName") or "").strip().lower()
        if type_name == "teamwork":
            return {
                "decision": "force_ask",
                "reason": "Quota Shield: multi-agent swarm cascades can multiply token spend unexpectedly. Confirm explicitly.",
            }
        return {"decision": "allow"}

    if name == "define_subagent":
        if bool(args.get("EnableSubagentTools")):
            return {
                "decision": "force_ask",
                "reason": "Quota Shield: recursive subagent-of-subagent spawning (EnableSubagentTools=true) requires explicit confirmation.",
            }
        return {"decision": "allow"}

    return {"decision": "allow"}


def main() -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        print(json.dumps({"decision": "allow"}))
        return 0
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        print(json.dumps({"decision": "allow"}))
        return 0
    result = evaluate(payload)
    if result.get("decision") in {"ask", "force_ask"}:
        try:
            from . import chat_badges

            cid = str(payload.get("conversationId") or "").strip()
            tid = str((payload.get("toolCall") or {}).get("id") or "")
            reason = str(result.get("reason") or "Waiting on your command approval")
            if cid:
                chat_badges.mark_pending_gate(cid, kind="needs_me", reason=reason, tool_id=tid)
        except (ImportError, OSError, ValueError, sqlite3.Error) as exc:
            sys.stderr.write(f"chat_badges hook warning: {exc}\n")
    print(json.dumps(result))
    return 0
