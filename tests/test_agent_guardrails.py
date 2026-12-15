"""Unit and hygiene tests for agent-guardrails."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_guardrails import (
    ceo_inbox,
    chat_badges,
    post_edit_lint,
    quota_guard,
    repo_lock,
    safety_gate,
)


class TestAgentGuardrails(unittest.TestCase):
    def test_safety_gate_blocks_catastrophic_and_allows_safe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vault = str(Path(td) / "vault")
            blocked_git = safety_gate.evaluate(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin main --force"}}}
            )
            self.assertEqual(blocked_git["decision"], "force_ask")

            blocked_sql = safety_gate.evaluate(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": "psql -c 'DROP DATABASE prod;'"}}}
            )
            self.assertEqual(blocked_sql["decision"], "force_ask")

            blocked_write = safety_gate.evaluate(
                {"toolCall": {"name": "write_file", "args": {"Path": f"{vault}/secret.json", "Content": "{}"}}},
                protected_roots=(vault,),
            )
            self.assertEqual(blocked_write["decision"], "force_ask")

            safe_git = safety_gate.evaluate(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": "git status --short"}}}
            )
            self.assertEqual(safe_git["decision"], "allow")

    def test_quota_guard_routing_and_context_banner(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tpath = Path(td)
            agents_dir = tpath / "agents"
            agents_dir.mkdir()
            (agents_dir / "research.md").write_text("---\nname: research\nmodel: flash\n---\n", encoding="utf-8")
            (agents_dir / "strategist.md").write_text("---\nname: strategist\nmodel: inherit\n---\n", encoding="utf-8")

            res_builtin = quota_guard.evaluate_pre_tool_use(
                {"toolCall": {"name": "invoke_subagent", "args": {"TypeName": "research", "Model": "inherit"}}},
                agents_dir=agents_dir,
                log_path=None,
                conserve_flag=tpath / "conserve.flag",
            )
            self.assertEqual(res_builtin["overwrite"]["Model"], "flash")

            res_heavy = quota_guard.evaluate_pre_tool_use(
                {
                    "toolCall": {
                        "name": "invoke_subagent",
                        "args": {"TypeName": "research", "Role": "Deep [HEAVY_MODEL_OK]", "Model": "inherit"},
                    }
                },
                agents_dir=agents_dir,
                log_path=None,
                conserve_flag=tpath / "conserve.flag",
            )
            self.assertNotIn("overwrite", res_heavy)

            tf = tpath / "transcript.jsonl"
            tf.write_text(
                json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 260_000, "cache_read_tokens": 0, "model": "pro"}) + "\n",
                encoding="utf-8",
            )
            db = tpath / "sum.db"
            con = sqlite3.connect(str(db))
            con.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, parent_conversation_id TEXT, nesting_depth INT)")
            con.execute("INSERT INTO conversation_summaries VALUES ('c1', '', 0)")
            con.commit()
            con.close()

            banner_res = quota_guard.evaluate_pre_invocation(
                {"conversationId": "c1", "invocationNum": 3, "transcriptPath": str(tf), "modelName": "pro"},
                db_path=db,
                state_path=tpath / "state.json",
                conserve_flag=tpath / "conserve.flag",
            )
            self.assertIn("injectSteps", banner_res)

    def test_repo_lock_acquire_conflict_stale_and_release(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ldir = Path(td) / "locks"
            ok1, _ = repo_lock.acquire("demo-repo", wait_sec=0, lock_dir=ldir, cid="chat-1", pid=os.getpid())
            self.assertTrue(ok1)

            ok2, _ = repo_lock.acquire("demo-repo", wait_sec=0, lock_dir=ldir, cid="chat-2", pid=os.getpid())
            self.assertFalse(ok2)

            lp = repo_lock.lock_path("demo-repo", ldir)
            dead_payload = {"repo": "demo-repo", "cid": "dead-chat", "pid": 999999, "ts": 9999999999.0}
            lp.write_text(json.dumps(dead_payload), encoding="utf-8")

            ok3, _ = repo_lock.acquire("demo-repo", wait_sec=0, lock_dir=ldir, cid="chat-2", pid=os.getpid())
            self.assertTrue(ok3)

            repo_lock.release("demo-repo", lock_dir=ldir)
            self.assertEqual(repo_lock.status(lock_dir=ldir)["active_locks"], [])

    def test_chat_badges_and_ceo_inbox_and_post_edit(self) -> None:
        title = chat_badges.apply_badge("🟢 Working Task", "needs_me")
        self.assertEqual(title, "🔴 Working Task")
        self.assertEqual(chat_badges.strip_badge(title), "Working Task")

        st, _, _ = chat_badges.classify_chat_status(last_assistant="Which option do you prefer?", last_speaker="assistant")
        self.assertEqual(st, "question")

        st_done, _, _ = chat_badges.classify_chat_status(last_assistant="100% finished and verified.", last_speaker="assistant")
        self.assertEqual(st_done, "done")

        self.assertEqual(
            ceo_inbox.classify_chat("IDLE", 0, "Work", "**What I need from you:**\n- Approve draft", ["Approve draft"], True, False),
            "punch_list",
        )

        with tempfile.TemporaryDirectory() as td:
            dev_root = Path(td)
            repo = dev_root / "app"
            (repo / ".git").mkdir(parents=True)
            f = repo / "mod.py"
            f.write_text("x = 1\n", encoding="utf-8")
            hit = post_edit_lint.resolve_dev_target(str(f), dev_roots=(dev_root,))
            self.assertIsNotNone(hit)

    def test_repo_hygiene(self) -> None:
        secret_patterns = (
            re.compile(r"\x2fUsers\x2f[A-Za-z0-9._-]+"),
            re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+\b"),
            re.compile(r"\b(?:sk_live|sk_test|gho_|ghp_|xoxb-|AKIA)[A-Za-z0-9_-]{8,}\b"),
        )
        for path in ROOT.rglob("*"):
            if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            self.assertNotIn("\u2014", text, f"Em-dash found in {path}")
            self.assertNotIn("\u2013", text, f"En-dash found in {path}")
            for pat in secret_patterns:
                m = pat.search(text)
                if m is not None:
                    self.fail(f"Disallowed literal {m.group(0)!r} found in {path}")


if __name__ == "__main__":
    unittest.main()
