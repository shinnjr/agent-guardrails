"""Live color-coded sidebar status badges for agent chats."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .config import get_state_dir

ANTIGRAVITY_DIR = Path.home() / ".gemini" / "antigravity"
SUMMARIES_DB = ANTIGRAVITY_DIR / "conversation_summaries.db"
BRAIN_DIR = ANTIGRAVITY_DIR / "brain"
STATE_DIR = get_state_dir()
STATE_FILE = STATE_DIR / "chat_badges_state.json"
LOG_FILE = STATE_DIR / "chat_badges.log"

BADGES: dict[str, str] = {
    "working": "🟢",
    "needs_me": "🔴",
    "question": "❓",
    "stalled": "⚠️",
    "done": "✅",
    "open": "💬",
}

STATUS_LABELS: dict[str, str] = {
    "working": "Working",
    "needs_me": "Needs Me",
    "question": "Question",
    "stalled": "Stalled",
    "done": "Done",
    "open": "Open",
}

ALL_PREFIX_TOKENS = ("🟢", "🔴", "❓", "⚠️", "⚠", "✅", "💬", "🟠", "🟡", "🔵", "🟣", "⏳")
BADGE_PREFIX_RE = re.compile(
    r"^(?:(?:" + "|".join(re.escape(tok) for tok in ALL_PREFIX_TOKENS) + r")\ufe0f?\s*)+"
)

STALLED_REASONS = {
    "ERROR",
    "MAX_INVOCATIONS",
    "MAX_FORCED_INVOCATIONS",
    "MAX_TOKEN_BUDGET_EXCEEDED",
    "USER_CANCELED",
}

NEEDS_ME_HEADER_RE = re.compile(
    r"(?:^|\n)\s*(?:#{1,4}\s*|\*\*)?(?:what i need from you|your to-dos|decision needed|action needed|approval needed|human gate)[^\n:]*:?\*?\*?",
    re.IGNORECASE,
)

HARD_ACTION_RE = re.compile(
    r"(?:say the word to send|reply\s+[\"']?(?:send|yes|approve|go)|"
    r"click\s+\*\*proceed\*\*|hit\s+\*?send\*?\s+in\s+gmail|"
    r"gmail\s+drafts?|unsent\s+.*draft|signed\s+request\s+forms?|for\s+signature|"
    r"waiting on your (?:approval|sign-?in|2fa|captcha|login)|"
    r"please (?:sign in|log in|complete the payment|solve the captcha|enter your 2fa)|"
    r"requires?\s+(?:explicit\s+user\s+confirmation|your\s+approval|your\s+signature|your\s+login)|"
    r"needs your (?:approval|signature|login))",
    re.IGNORECASE,
)

OPINION_QUESTION_RE = re.compile(
    r"(?:\btell\s+me\s+(?:which|what|if|whether|how|your|one|two|three|a\s+few|\d+)\b|"
    r"\blet\s+me\s+know\s+(?:which|what|if|whether)\b|"
    r"\bpick\s+(?:1|one|which|your|the)\b|"
    r"\bwhich\s+(?:numbers?|items?|avenues?|ideas?|ones?|options?|markets?|states?|direction|approach|tier)\b|"
    r"\b(?:do\s+you\s+want|would\s+you\s+(?:like|rather|prefer)|should\s+(?:i|we)|want\s+me\s+to)\b|"
    r"\bwhat\s+do\s+you\s+think\b|\byour\s+(?:opinion|preference|call|take|pick)\b)",
    re.IGNORECASE,
)

NONE_NEEDED_RE = re.compile(
    r"(?:what i need from you|your to-dos)[^:\n]*:?\*?\*?\s*:?\s*(?:\n\s*[-*]\s*)?(?:none|nothing)\b",
    re.IGNORECASE,
)

DONE_RE = re.compile(
    r"(?:nothing (?:else )?is left|100% (?:done|finished|wrapped|complete|verified|live|safe to archive|clean to close)|"
    r"safe to (?:close|archive)|completely (?:done|wrapped|finished)|ready to (?:close|archive|park)|"
    r"\ball set to close\b|\bcrossed the finish line\b|\bfinished and live\b|\b(?:is|are) live right now\b|"
    r"\b(?:shipped|deployed|verified) (?:it )?live\b|\bverified live and passing\b|\bvisually verified\b|"
    r"\ball (?:checks|tests) (?:are )?(?:verified live and )?pass(?:ed|ing)\b)",
    re.IGNORECASE,
)

IDEATE_RE = re.compile(
    r"(?:venture research lab|brainstorm|mull it over|keep it parked|playbooks? to consider)",
    re.IGNORECASE,
)

URL_OR_PATH_QUESTION_RE = re.compile(r"https?://\S+\?\S*|\S+\.\w+\?\S*")
PENDING_STALE_SECONDS = 3600 * 6


def log_debug(msg: str) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        ts = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines = []
        if LOG_FILE.is_file():
            lines = LOG_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()[-199:]
        lines.append(f"[{ts}] {msg}")
        LOG_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass


def strip_badge(title: str) -> str:
    return BADGE_PREFIX_RE.sub("", title or "").strip()


def apply_badge(title: str, status: str) -> str:
    clean = strip_badge(title)
    if not clean:
        return ""
    icon = BADGES.get(status)
    if not icon:
        return clean
    return f"{icon} {clean}"


def load_state(state_file: Path = STATE_FILE) -> dict[str, Any]:
    if not state_file.is_file():
        return {}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state: dict[str, Any], state_file: Path = STATE_FILE) -> None:
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_file.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        tmp.replace(state_file)
    except OSError:
        pass


def get_ls_creds(state_file: Path = STATE_FILE) -> tuple[str, str]:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if addr and token:
        return addr, token
    state = load_state(state_file)
    cached = state.get("_ls_creds")
    if isinstance(cached, dict):
        c_addr = str(cached.get("address") or "").strip()
        c_tok = str(cached.get("token") or "").strip()
        if c_addr and c_tok:
            return c_addr, c_tok
    return "", ""


def cache_ls_creds(state_file: Path = STATE_FILE) -> None:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not (addr and token):
        return
    state = load_state(state_file)
    prev = state.get("_ls_creds")
    if isinstance(prev, dict) and prev.get("address") == addr and prev.get("token") == token:
        return
    state["_ls_creds"] = {
        "address": addr,
        "token": token,
        "updated_at": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    save_state(state, state_file)


def resolve_root_conversation(cid: str, summaries_db: Path = SUMMARIES_DB) -> str:
    if not cid or not summaries_db.is_file():
        return cid
    cur = cid
    seen: set[str] = set()
    try:
        con = sqlite3.connect(f"file:{summaries_db}?mode=ro", uri=True, timeout=2.0)
        try:
            for _ in range(6):
                if cur in seen:
                    break
                seen.add(cur)
                row = con.execute(
                    "SELECT parent_conversation_id FROM conversation_summaries WHERE conversation_id = ?",
                    (cur,),
                ).fetchone()
                parent = str(row[0] or "").strip() if row else ""
                if not parent:
                    break
                cur = parent
        finally:
            con.close()
    except sqlite3.Error:
        pass
    return cur


def call_conversation_api(method: str, payload: dict[str, Any], timeout: float = 2.0) -> dict[str, Any] | None:
    addr, token = get_ls_creds()
    if not (addr and token):
        return None
    norm_addr = addr.replace("localhost:", "127.0.0.1:")
    url = f"http://{norm_addr}/product.v1.ConversationService/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {"_not_found": True}
        log_debug(f"API {method} HTTP {exc.code}")
        return None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        log_debug(f"API {method} failed: {exc}")
        return None


def strip_example_prose(text: str) -> str:
    cleaned = re.sub(r"`[^`]*`", " ", text)
    cleaned = re.sub(r"\([^)]{0,140}\)", " ", cleaned)
    cleaned = re.sub(r'["\u201c][^"\u201d]{0,120}["\u201d]', " ", cleaned)
    return cleaned


def extract_action_bullets(text: str) -> list[str]:
    if not text or NONE_NEEDED_RE.search(text[-1000:]):
        return []
    m = re.search(
        r"(?:^|\n)\s*(?:#{1,4}\s*|\*\*)?(?:What I need from you|Your To-Dos|Decision needed|Action needed|Approval needed)[^\n:]*:?\*?\*?(.*)$",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not m:
        return []
    block = m.group(1)
    bullets: list[str] = []
    for raw in block.splitlines():
        s = raw.strip()
        if not s:
            continue
        if re.match(r"^(?:[-*•]|\d+\.)\s+", s):
            item = re.sub(r"^(?:[-*•]|\d+\.)\s+", "", s).strip()
            if item and item.lower() not in ("none", "none.", "nothing", "nothing."):
                bullets.append(item)
    return bullets


def ends_with_question(text: str) -> bool:
    if not text:
        return False
    cleaned = re.sub(r"```.*?```", "", text, flags=re.DOTALL).strip()
    if not cleaned:
        return False
    tail = cleaned[-600:]
    tail = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", tail)
    tail = URL_OR_PATH_QUESTION_RE.sub("", tail)
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", tail) if p.strip()]
    if not paragraphs:
        return False
    last_para = paragraphs[-1]
    if last_para.rstrip(" *\"')").endswith("?"):
        return True
    for line in last_para.splitlines()[-3:]:
        if line.strip().rstrip(" *\"')").endswith("?"):
            return True
    return False


def parse_iso_age_seconds(iso_str: str) -> float:
    if not iso_str:
        return 0.0
    try:
        norm = iso_str.strip().replace(" ", "T")
        if norm.endswith("Z"):
            norm = norm[:-1] + "+00:00"
        elif "+" not in norm[10:] and "-" not in norm[10:]:
            norm += "+00:00"
        parsed = dt.datetime.fromisoformat(norm)
        return max(0.0, (dt.datetime.now(dt.UTC) - parsed).total_seconds())
    except ValueError:
        return 0.0


def classify_chat_status(
    *,
    run_status: str = "",
    busy: bool = False,
    termination_reason: str = "",
    error: str = "",
    fully_idle: bool | None = None,
    title: str = "",
    last_assistant: str = "",
    last_speaker: str = "",
    last_step_age: float = 999.0,
    asked_question_tool: bool = False,
    pending_gate: dict[str, Any] | None = None,
    blocked_subagent_reason: str | None = None,
    is_current_running: bool = False,
) -> tuple[str, list[str], str]:
    if pending_gate:
        kind = str(pending_gate.get("kind") or "needs_me")
        reason = str(pending_gate.get("reason") or "Waiting on your approval")
        return kind, [reason], reason

    if blocked_subagent_reason:
        return "needs_me", [blocked_subagent_reason], blocked_subagent_reason

    if is_current_running:
        return "working", [], "Currently running"

    if error or (termination_reason and termination_reason in STALLED_REASONS):
        why = error[:120] if error else f"Stopped ({termination_reason.lower().replace('_', ' ')})"
        return "stalled", [], why

    if fully_idle is False:
        return "working", [], "Waiting on background tasks or subagents"

    if run_status in ("CASCADE_RUN_STATUS_RUNNING", "RUN_STATE_RUNNING"):
        return "working", [], "Actively running"

    if busy:
        return "working", [], "Background tasks or timers active"

    if last_speaker == "user" and not busy:
        if last_step_age < 20.0:
            return "working", [], "Starting turn after your message"
        return "stalled", [], "Waiting on agent reply (idle after user message)"

    bullets = extract_action_bullets(last_assistant)
    tail = last_assistant[-1000:] if last_assistant else ""
    bullet_text = "\n".join(bullets)

    if bullets:
        if DONE_RE.search(tail) and all(("optional" in b.lower() or "skip" in b.lower()) for b in bullets):
            return "done", [], "Completed (optional notes only)"
        if OPINION_QUESTION_RE.search(bullet_text) and not HARD_ACTION_RE.search(bullet_text):
            return "question", bullets, bullets[0][:140]
        return "needs_me", bullets, bullets[0][:140]

    tail_no_examples = strip_example_prose(tail)
    if not NONE_NEEDED_RE.search(tail):
        if NEEDS_ME_HEADER_RE.search(tail):
            if OPINION_QUESTION_RE.search(tail) and not HARD_ACTION_RE.search(tail):
                return "question", [], "Waiting on your opinion or pick"
            return "needs_me", [], "Waiting on your approval, reply, or action"
        if HARD_ACTION_RE.search(tail_no_examples):
            return "needs_me", [], "Waiting on your approval, reply, or action"

    if asked_question_tool or ends_with_question(last_assistant):
        return "question", [], "Waiting on your opinion or answer"

    closing_tail = tail_no_examples[-450:]
    if OPINION_QUESTION_RE.search(closing_tail) and not DONE_RE.search(closing_tail):
        return "question", [], "Waiting on your opinion or answer"

    done_window = f"{(last_assistant or '')[:500]}\n{(last_assistant or '')[-1400:]}"
    if DONE_RE.search(done_window) or NONE_NEEDED_RE.search(tail):
        return "done", [], "Completed with nothing needed from you"

    if IDEATE_RE.search(f"{title}\n{tail}"):
        return "open", [], "Open ideation / discussion"

    return "open", [], "Idle with no blockers"


def mark_pending_gate(
    cid: str,
    *,
    kind: str = "needs_me",
    reason: str = "Waiting on your approval",
    tool_id: str = "",
) -> None:
    if not cid:
        return
    cache_ls_creds()
    root_cid = resolve_root_conversation(cid)
    state = load_state()
    pending = state.get("_pending_gates")
    if not isinstance(pending, dict):
        pending = {}
    pending[cid] = {
        "root_cid": root_cid,
        "kind": kind,
        "reason": reason[:180],
        "tool_id": tool_id,
        "ts": time.time(),
    }
    state["_pending_gates"] = pending
    save_state(state)
    update_conversation_badge(root_cid, kind, force=True, timeout=1.5)


def clear_pending_gate(cid: str, *, restore_working: bool = True) -> None:
    if not cid:
        return
    state = load_state()
    pending = state.get("_pending_gates")
    if not isinstance(pending, dict) or cid not in pending:
        return
    entry = pending.pop(cid, None)
    state["_pending_gates"] = pending
    save_state(state)
    if restore_working and isinstance(entry, dict):
        root_cid = str(entry.get("root_cid") or resolve_root_conversation(cid))
        still_blocked = any(isinstance(v, dict) and v.get("root_cid") == root_cid for v in pending.values())
        if not still_blocked:
            update_conversation_badge(root_cid, "working", force=True, timeout=1.5)


def update_conversation_badge(
    conversation_id: str,
    status: str,
    *,
    known_title: str | None = None,
    force: bool = False,
    timeout: float = 2.0,
) -> dict[str, Any]:
    state = load_state()
    prev_entry = state.get(conversation_id)
    if isinstance(prev_entry, dict) and prev_entry.get("skip_subagent"):
        return {"changed": False, "skipped": "subagent"}
    if (
        not force
        and isinstance(prev_entry, dict)
        and prev_entry.get("status") == status
        and known_title
        and known_title.startswith(BADGES.get(status, "") + " ")
    ):
        return {"changed": False, "status": status, "title": known_title}

    current_title = known_title
    if current_title is None:
        conv = call_conversation_api("GetConversation", {"conversationId": conversation_id}, timeout=timeout)
        if not conv:
            return {"changed": False, "error": "get_failed"}
        if conv.get("_not_found") or (conv.get("metadata") or {}).get("parentConversationId"):
            state[conversation_id] = {"skip_subagent": True}
            save_state(state)
            return {"changed": False, "skipped": "subagent"}
        current_title = str((conv.get("annotations") or {}).get("title") or "").strip()

    if not current_title:
        return {"changed": False, "skipped": "untitled"}

    new_title = apply_badge(current_title, status)
    if not new_title or new_title == current_title:
        state[conversation_id] = {
            "status": status,
            "title": current_title,
            "updated_at": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        save_state(state)
        return {"changed": False, "status": status, "title": current_title}

    updated = call_conversation_api(
        "UpdateConversation",
        {"conversationId": conversation_id, "annotations": {"title": new_title}},
        timeout=timeout,
    )
    if not updated:
        return {"changed": False, "error": "update_failed"}

    state[conversation_id] = {
        "status": status,
        "title": new_title,
        "updated_at": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    save_state(state)
    return {"changed": True, "status": status, "old_title": current_title, "title": new_title}


def extract_transcript_signals(transcript_path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {
        "last_user": "",
        "last_assistant": "",
        "last_assistant_at": "",
        "last_speaker": "",
        "last_step_at": "",
        "asked_question_tool": False,
        "has_transcript": False,
    }
    if not transcript_path.is_file():
        return info
    info["has_transcript"] = True
    try:
        size = transcript_path.stat().st_size
        with transcript_path.open("rb") as fh:
            if size > 524_288:
                fh.seek(size - 524_288)
                fh.readline()
            raw_lines = fh.read().decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return info

    for line in raw_lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        typ = str(obj.get("type") or "")
        content = obj.get("content")
        info["last_step_at"] = str(obj.get("created_at") or "")
        if typ == "USER_INPUT" and obj.get("source") == "USER_EXPLICIT" and isinstance(content, str) and content.strip():
            info["last_user"] = content.strip()
            info["last_speaker"] = "user"
            info["asked_question_tool"] = False
        elif typ == "PLANNER_RESPONSE":
            if isinstance(content, str) and content.strip():
                info["last_assistant"] = content.strip()
                info["last_assistant_at"] = str(obj.get("created_at") or "")
                info["last_speaker"] = "assistant"
                info["asked_question_tool"] = False
            for tc in obj.get("tool_calls") or obj.get("toolCalls") or []:
                if isinstance(tc, dict) and tc.get("name") == "ask_question":
                    info["asked_question_tool"] = True
    return info


def scan_open_conversations(days: int = 14) -> list[dict[str, Any]]:
    if not SUMMARIES_DB.is_file():
        return []
    cutoff = (dt.datetime.now(dt.UTC) - dt.timedelta(days=days)).strftime("%Y-%m-%d")
    con = sqlite3.connect(f"file:{SUMMARIES_DB}?mode=ro", uri=True, timeout=5.0)
    try:
        rows = con.execute(
            """
            SELECT s.conversation_id, s.title, s.status, COALESCE(s.not_fully_idle, 0), s.last_modified_time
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
        con.close()

    results: list[dict[str, Any]] = []
    for cid, title, run_status, busy, lmt in rows:
        tpath = BRAIN_DIR / cid / ".system_generated" / "logs" / "transcript.jsonl"
        sig = extract_transcript_signals(tpath)
        if not sig["has_transcript"]:
            continue
        status_key, bullets, reason = classify_chat_status(
            run_status=str(run_status or ""),
            busy=bool(busy),
            title=strip_badge(str(title or "")),
            last_assistant=sig["last_assistant"],
            last_speaker=sig["last_speaker"],
            last_step_age=parse_iso_age_seconds(sig["last_step_at"]),
            asked_question_tool=sig["asked_question_tool"],
        )
        results.append(
            {
                "conversation_id": cid,
                "title": strip_badge(str(title or "")),
                "raw_title": str(title or ""),
                "status": status_key,
                "badge": BADGES[status_key],
                "label": STATUS_LABELS[status_key],
                "last_modified_time": str(lmt or "")[:19],
                "reason": reason,
                "action_bullets": bullets,
            }
        )
    return results


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Live sidebar status badges for open chats")
    ap.add_argument("--scan", action="store_true", help="Read-only JSON scan of open chats")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.scan:
        chats = scan_open_conversations(days=args.days)
        print(json.dumps({"count": len(chats), "chats": chats}, indent=2))
        return 0

    raw = sys.stdin.read().strip()
    event_name = ""
    if raw:
        try:
            payload = json.loads(raw)
            event_name = str(payload.get("hookEventName") or "")
        except json.JSONDecodeError:
            pass
    if event_name == "PreToolUse":
        print(json.dumps({"decision": "allow"}))
    else:
        print("{}")
    return 0
