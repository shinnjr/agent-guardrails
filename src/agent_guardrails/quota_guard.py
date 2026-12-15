"""Mechanical Quota Guard hook (PreToolUse + PreInvocation)."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

from .config import get_state_dir

HOME = Path.home().resolve()
AGENTS_DIR = HOME / ".gemini" / "config" / "agents"
SUMMARIES_DB = HOME / ".gemini" / "antigravity" / "conversation_summaries.db"
STATE_DIR = get_state_dir()
EVENTS_LOG = STATE_DIR / "quota_guard_events.jsonl"
STATE_FILE = STATE_DIR / "quota_guard_state.json"
CONSERVE_FLAG = STATE_DIR / "conserve_quota.flag"

MAX_LOG_BYTES = 5 * 1024 * 1024
HEAVY_OVERRIDE_TAG = "[HEAVY_MODEL_OK]"

FORCE_FLASH_BUILTINS = {"self", "research", "browser"}
CONSERVE_LITE_SUBAGENTS = {"research", "reviewer", "auditor", "cold-critic"}
UNTOUCHED_SUBAGENTS = {"image-generator", "teamwork"}

CTX_WARN_THRESHOLD = 250_000
CONSERVE_CTX_WARN_THRESHOLD = 120_000
CONSERVE_HEAVY_CTX_THRESHOLD = 80_000
HEAVY_MODEL_CTX_THRESHOLD = 120_000
CTX_RESET_THRESHOLD = 100_000
WARN_COOLDOWN_INVOCATIONS = 25
CONSERVE_WARN_COOLDOWN_INVOCATIONS = 10
HEAVY_WARN_COOLDOWN_INVOCATIONS = 20

MODEL_FRONTMATTER_RE = re.compile(r"^model:\s*([a-zA-Z0-9_-]+)\s*$", re.MULTILINE)


def load_agent_model_pins(agents_dir: Path = AGENTS_DIR) -> dict[str, str]:
    pins: dict[str, str] = {}
    if not agents_dir.is_dir():
        return pins
    for md_path in agents_dir.glob("*.md"):
        try:
            head = md_path.read_text(encoding="utf-8", errors="ignore")[:1200]
        except OSError:
            continue
        if not head.startswith("---"):
            continue
        end = head.find("\n---", 3)
        front = head[:end] if end != -1 else head
        m = MODEL_FRONTMATTER_RE.search(front)
        if m:
            pins[md_path.stem.lower()] = m.group(1).strip().lower()
    return pins


def is_ultra_heavy_model(raw: str, *, conserve_on: bool = False) -> bool:
    low = (raw or "").lower()
    if "opus" in low:
        return True
    if "xhigh" in low:
        return conserve_on or ("flash" not in low and "hydrogen" not in low)
    return False


def append_event(event: dict[str, Any], log_path: Path = EVENTS_LOG) -> None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if log_path.exists() and log_path.stat().st_size > MAX_LOG_BYTES:
            rotated = log_path.with_suffix(".jsonl.1")
            try:
                log_path.replace(rotated)
            except OSError:
                pass
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, separators=(",", ":")) + "\n")
    except OSError as exc:
        sys.stderr.write(f"quota_guard log warning: {exc}\n")


def load_state(state_path: Path = STATE_FILE) -> dict[str, Any]:
    if not state_path.exists():
        return {}
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state: dict[str, Any], state_path: Path = STATE_FILE) -> None:
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        if len(state) > 60:
            items = sorted(state.items(), key=lambda kv: kv[1].get("updated_at", ""), reverse=True)[:60]
            state = dict(items)
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        tmp.replace(state_path)
    except OSError as exc:
        sys.stderr.write(f"quota_guard state warning: {exc}\n")


def evaluate_pre_tool_use(
    payload: dict[str, Any],
    *,
    agents_dir: Path = AGENTS_DIR,
    log_path: Path | None = EVENTS_LOG,
    conserve_flag: Path = CONSERVE_FLAG,
) -> dict[str, Any]:
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "")
    if tool_name != "invoke_subagent":
        return {"decision": "allow"}

    args = tool_call.get("args") or {}
    type_name = str(args.get("TypeName") or "").strip().lower()
    requested = str(args.get("Model") or "").strip().lower()
    role = str(args.get("Role") or "").strip()
    prompt = str(args.get("Prompt") or "")
    parent_model = str(payload.get("modelName") or "")
    cid = str(payload.get("conversationId") or "")

    has_heavy_tag = (HEAVY_OVERRIDE_TAG in role) or (HEAVY_OVERRIDE_TAG in prompt)
    conserve_on = conserve_flag.exists()
    pins = load_agent_model_pins(agents_dir)
    pinned = pins.get(type_name)

    action = "allow"
    effective = requested or (pinned or "inherit")
    result: dict[str, Any] = {"decision": "allow"}

    if type_name in UNTOUCHED_SUBAGENTS:
        action = "allow_untouched"
    elif has_heavy_tag:
        action = "allow_explicit_heavy"
        effective = requested or "inherit"
    elif conserve_on and type_name in CONSERVE_LITE_SUBAGENTS and requested != "flash_lite":
        action = "conserve_downgrade_lite"
        effective = "flash_lite"
        result = {"decision": "allow", "overwrite": {"Model": "flash_lite"}}
    elif requested in {"flash", "flash_lite"}:
        action = "allow_light"
        effective = requested
    elif conserve_on and pinned == "inherit" and requested in {"", "inherit", "pro"}:
        action = "conserve_downgrade_flash"
        effective = "flash"
        result = {"decision": "allow", "overwrite": {"Model": "flash"}}
    elif pinned == "inherit" and requested in {"", "inherit"}:
        action = "allow_pinned_inherit"
        effective = "inherit"
    elif pinned == "flash_lite":
        action = "auto_downgrade"
        effective = "flash_lite"
        result = {"decision": "allow", "overwrite": {"Model": "flash_lite"}}
    elif pinned == "flash" or type_name in FORCE_FLASH_BUILTINS or type_name not in pins or requested == "pro":
        action = "auto_downgrade"
        effective = "flash"
        result = {"decision": "allow", "overwrite": {"Model": "flash"}}

    if log_path is not None:
        append_event(
            {
                "ts": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
                "conversation_id": cid[:12],
                "parent_model": parent_model,
                "type_name": type_name,
                "role": role[:60],
                "requested_model": requested or "(omitted)",
                "effective_model": effective,
                "action": action,
            },
            log_path=log_path,
        )
    return result


def is_root_conversation(cid: str, db_path: Path = SUMMARIES_DB) -> bool:
    if not cid or not db_path.exists():
        return True
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
        try:
            row = con.execute(
                "SELECT parent_conversation_id, nesting_depth FROM conversation_summaries WHERE conversation_id = ?",
                (cid,),
            ).fetchone()
        finally:
            con.close()
        if not row:
            return True
        parent_id, depth = row
        return (not parent_id) and (int(depth or 0) == 0)
    except (sqlite3.Error, ValueError, OSError):
        return True


def read_latest_usage(transcript_path: str) -> tuple[int, str]:
    if not transcript_path:
        return 0, ""
    p = Path(os.path.expanduser(transcript_path))
    if not p.is_file():
        return 0, ""
    try:
        size = p.stat().st_size
        with p.open("rb") as f:
            if size > 65536:
                f.seek(size - 65536)
            chunk = f.read().decode("utf-8", errors="ignore")
    except OSError:
        return 0, ""

    for line in reversed(chunk.splitlines()):
        if "input_tokens" not in line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        inp = int(obj.get("input_tokens") or 0)
        cache = int(obj.get("cache_read_tokens") or 0)
        if inp or cache:
            model = str(obj.get("model") or "")
            return inp + cache, model
    return 0, ""


def evaluate_pre_invocation(
    payload: dict[str, Any],
    *,
    db_path: Path = SUMMARIES_DB,
    state_path: Path = STATE_FILE,
    conserve_flag: Path = CONSERVE_FLAG,
) -> dict[str, Any]:
    cid = str(payload.get("conversationId") or "").strip()
    if not cid or not is_root_conversation(cid, db_path=db_path):
        return {}

    inv_num = int(payload.get("invocationNum") or 0)
    transcript_path = str(payload.get("transcriptPath") or "")
    ctx_tokens, last_model = read_latest_usage(transcript_path)
    model_str = last_model or str(payload.get("modelName") or "")
    model_low = model_str.lower()
    conserve_on = conserve_flag.exists()

    if conserve_on and ("neon" in model_low or "opus" in model_low):
        ctx_threshold = CONSERVE_HEAVY_CTX_THRESHOLD
    elif conserve_on:
        ctx_threshold = CONSERVE_CTX_WARN_THRESHOLD
    else:
        ctx_threshold = CTX_WARN_THRESHOLD
    ctx_cooldown = CONSERVE_WARN_COOLDOWN_INVOCATIONS if conserve_on else WARN_COOLDOWN_INVOCATIONS
    reset_threshold = min(CTX_RESET_THRESHOLD, max(40_000, ctx_threshold - 20_000))

    state = load_state(state_path)
    entry = state.get(cid) or {}
    now_iso = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")

    if ctx_tokens > 0 and ctx_tokens < reset_threshold:
        if entry.get("last_ctx_warn_inv") or entry.get("last_heavy_warn_inv"):
            entry["last_ctx_warn_inv"] = -999
            entry["last_heavy_warn_inv"] = -999
            entry["updated_at"] = now_iso
            state[cid] = entry
            save_state(state, state_path)
        return {}

    banner: str | None = None
    ctx_k = round(ctx_tokens / 1000)
    pretty = model_str or "current model"

    if is_ultra_heavy_model(model_str, conserve_on=conserve_on) and ctx_tokens >= HEAVY_MODEL_CTX_THRESHOLD:
        last_warn = int(entry.get("last_heavy_warn_inv", -999))
        if inv_num - last_warn >= HEAVY_WARN_COOLDOWN_INVOCATIONS or inv_num < last_warn:
            banner = (
                f"Quota Guard: Running on {pretty} at {ctx_k}K context. "
                "Step down to a lighter model or run /compact once this turn finishes."
            )
            entry["last_heavy_warn_inv"] = inv_num
            entry["updated_at"] = now_iso
            state[cid] = entry
            save_state(state, state_path)
    elif ctx_tokens >= ctx_threshold:
        last_warn = int(entry.get("last_ctx_warn_inv", -999))
        if inv_num - last_warn >= ctx_cooldown or inv_num < last_warn:
            banner = (
                f"Quota Guard: This chat is at {ctx_k}K context on {pretty}. "
                "Run /compact or start a fresh chat to cut per-turn token usage."
            )
            entry["last_ctx_warn_inv"] = inv_num
            entry["updated_at"] = now_iso
            state[cid] = entry
            save_state(state, state_path)

    if not banner:
        return {}
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "",
                    "metadata": {"user_markdown": banner},
                }
            }
        ]
    }


def evaluate(payload: dict[str, Any]) -> dict[str, Any]:
    event = str(payload.get("hookEventName") or "")
    if event == "PreToolUse":
        return evaluate_pre_tool_use(payload)
    if event == "PreInvocation":
        return evaluate_pre_invocation(payload)
    return {}


def main() -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        print("{}")
        return 0
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        print("{}")
        return 0
    try:
        result = evaluate(payload)
    except (OSError, ValueError, KeyError, sqlite3.Error, json.JSONDecodeError) as exc:
        sys.stderr.write(f"quota_guard eval warning: {exc}\n")
        event = str(payload.get("hookEventName") or "")
        result = {"decision": "allow"} if event == "PreToolUse" else {}
    print(json.dumps(result))
    return 0
