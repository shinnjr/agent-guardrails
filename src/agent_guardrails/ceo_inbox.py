"""Read-only CEO Inbox triage across open agent chats."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

ANTIGRAVITY_DIR = Path.home() / ".gemini" / "antigravity"
SUMMARIES_DB = ANTIGRAVITY_DIR / "conversation_summaries.db"
BRAIN_DIR = ANTIGRAVITY_DIR / "brain"

ACTION_RE = re.compile(
    r"(?:\*\*(?:what i need from you|your to-dos|decision needed|next steps?)[^*]*\*\*)"
    r"|(?:reply\s+[\"'])"
    r"|(?:click\s+\*\*)"
    r"|(?:let me know if you want)",
    re.IGNORECASE,
)

DONE_RE = re.compile(
    r"(?:nothing (?:else )?is left|100% (?:done|finished|wrapped|safe to archive|clean to close)|"
    r"safe to (?:close|archive)|completely (?:done|wrapped)|ready to (?:close|archive|park))",
    re.IGNORECASE,
)

IDEATE_RE = re.compile(
    r"(?:venture research lab|brainstorm|idea|red-team|scope and hostile|mull it over|keep it parked)",
    re.IGNORECASE,
)


def extract_live_turns(cid: str, brain_dir: Path = BRAIN_DIR) -> tuple[str, str, str, bool]:
    tpath = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    if not tpath.is_file():
        return "", "", "", False
    last_user = ""
    last_asst = ""
    last_asst_at = ""
    last_speaker = ""
    try:
        with tpath.open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if '"PLANNER_RESPONSE"' not in line and '"USER_INPUT"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                typ = obj.get("type")
                content = obj.get("content")
                if not isinstance(content, str) or not content.strip():
                    continue
                if typ == "USER_INPUT" and obj.get("source") == "USER_EXPLICIT":
                    clean = (
                        content.split("<USER_REQUEST>")[-1].split("</USER_REQUEST>")[0].strip()
                        if "<USER_REQUEST>" in content
                        else content.strip()
                    )
                    last_user = clean
                    last_speaker = "user"
                elif typ == "PLANNER_RESPONSE":
                    last_asst = content.strip()
                    last_asst_at = str(obj.get("created_at") or "")
                    last_speaker = "assistant"
    except OSError:
        return "", "", "", False
    return last_user, last_asst, last_asst_at, (last_speaker == "user")


def extract_action_bullets(text: str) -> list[str]:
    if not text:
        return []
    m = re.search(
        r"\*\*(?:What I need from you|Your To-Dos|Decision needed)[^*]*\*\*:?(.*)$",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not m:
        return []
    block = m.group(1)
    bullets: list[str] = []
    for raw in block.splitlines():
        s = raw.strip()
        if re.match(r"^(?:[-*]|\d+\.)\s+", s):
            bullets.append(re.sub(r"^(?:[-*]|\d+\.)\s+", "", s).strip())
    return bullets


def classify_chat(
    status: str,
    busy: int,
    title: str,
    last_asst: str,
    action_bullets: list[str],
    is_current: bool,
    user_waiting_on_agent: bool,
) -> str:
    if not is_current and (user_waiting_on_agent or status == "CASCADE_RUN_STATUS_RUNNING" or busy):
        return "building_or_ideating"
    if IDEATE_RE.search(f"{title}\n{last_asst[-600:]}") and not action_bullets:
        return "building_or_ideating"
    if action_bullets:
        if DONE_RE.search(last_asst[-700:]) and all(
            "optional" in b.lower() or "skip" in b.lower() for b in action_bullets
        ):
            return "done"
        return "punch_list"
    if ACTION_RE.search(last_asst[-700:]) and not DONE_RE.search(last_asst[-700:]):
        return "punch_list"
    if DONE_RE.search(last_asst[-700:]):
        return "done"
    return "building_or_ideating"


def scan_open_chats(
    days: int,
    current_cid: str,
    *,
    summaries_db: Path = SUMMARIES_DB,
    brain_dir: Path = BRAIN_DIR,
) -> list[dict[str, Any]]:
    if not summaries_db.is_file():
        return []
    cutoff = (dt.datetime.now(dt.UTC) - dt.timedelta(days=days)).strftime("%Y-%m-%d")
    scon = sqlite3.connect(f"file:{summaries_db}?mode=ro", uri=True, timeout=10.0)
    try:
        rows = scon.execute(
            """
            SELECT s.conversation_id, s.title, s.status, COALESCE(s.not_fully_idle, 0),
                   s.last_modified_time
            FROM conversation_summaries s
            LEFT JOIN conversations_fts f ON f.conversation_id = s.conversation_id
            WHERE (s.parent_conversation_id IS NULL OR s.parent_conversation_id = '')
              AND COALESCE(s.killed, 0) = 0
              AND s.title IS NOT NULL AND s.title != ''
              AND s.last_modified_time >= ?
            GROUP BY s.conversation_id
            HAVING MAX(COALESCE(f.archived, 0)) = 0
            ORDER BY s.last_modified_time DESC
            """,
            (cutoff,),
        ).fetchall()
    finally:
        scon.close()

    results: list[dict[str, Any]] = []
    for cid, title, status, busy, lmt in rows:
        last_user, last_asst, last_asst_at, waiting = extract_live_turns(cid, brain_dir=brain_dir)
        bullets = extract_action_bullets(last_asst)
        bucket = classify_chat(
            status=str(status or ""),
            busy=int(busy or 0),
            title=str(title or ""),
            last_asst=last_asst,
            action_bullets=bullets,
            is_current=(cid == current_cid),
            user_waiting_on_agent=waiting,
        )
        results.append(
            {
                "conversation_id": cid,
                "title": title,
                "status": status,
                "busy": int(busy or 0),
                "last_modified_time": str(lmt or "")[:19],
                "last_assistant_at": last_asst_at[:19],
                "bucket": bucket,
                "action_bullets": bullets,
                "last_user_snippet": last_user.replace("\n", " ")[:140],
                "last_assistant_tail": last_asst[-600:].replace("\n", " | "),
            }
        )
    return results


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Consolidate open sidebar chats into CEO Inbox buckets.")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--current-cid", default="")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    items = scan_open_chats(days=args.days, current_cid=args.current_cid)
    if args.json:
        print(json.dumps({"count": len(items), "chats": items}, indent=2))
        return 0

    by_bucket: dict[str, list[dict[str, Any]]] = {
        "punch_list": [],
        "building_or_ideating": [],
        "done": [],
    }
    for it in items:
        by_bucket.setdefault(it["bucket"], []).append(it)

    for label, key in (
        ("PUNCH-LIST (waiting on checkoffs)", "punch_list"),
        ("BUILDING / IDEATING (leave open)", "building_or_ideating"),
        ("DONE (safe to close)", "done"),
    ):
        group = by_bucket.get(key, [])
        print(f"\n=== {label} ({len(group)}) ===")
        for it in group:
            print(f"- {it['title']} ({it['conversation_id'][:8]} | {it['last_modified_time']} | {it['status']})")
            if it["action_bullets"]:
                for b in it["action_bullets"]:
                    print(f"    * {b}")
            else:
                print(f"    > {it['last_assistant_tail'][-220:]}")
    return 0
