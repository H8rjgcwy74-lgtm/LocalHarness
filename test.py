"""
test.py — Local Harness 核心回归测试（标准库 unittest，无外部依赖）

运行：
    .venv/bin/python test.py
    .venv/bin/python -m unittest -v test

原则：
  * 全部离线：不读真实 .env，不调用 LM Studio，不写真实 data/；
  * 每个用例使用独立临时 workspace；
  * 先守核心不变量，不追求 UI 全覆盖。
"""
from __future__ import annotations

import json
import os
import pathlib
import tempfile
import time
import unittest

from langchain_core.messages import HumanMessage, AIMessage, ToolMessage

import error_log
import harness_core as hc
import lh_db
from audit_log import get_audit, read_events, verify_chain
from session_store import SessionStore

# CI / 无显示环境：跳过依赖 Tk 的用例（CI 里由 gui-smoke job 在 macOS 上补跑）。
_SKIP_GUI = os.environ.get("HARNESS_SKIP_GUI", "").strip().lower() not in (
    "", "0", "false", "no")


class Base(unittest.TestCase):
    def setUp(self):
        self.ws = pathlib.Path(tempfile.mkdtemp(prefix="lh_test_"))
        error_log.install_hooks(self.ws)
        self.store = SessionStore(self.ws)

    def tearDown(self):
        # 清掉全局 auditor，避免用例之间串 workspace
        import audit_log
        audit_log._AUDITORS.clear()


class PathAndToolTests(Base):
    def test_workspace_escape_rejected(self):
        with self.assertRaises(PermissionError):
            hc.safe_resolve(self.ws, "../outside.txt")

    def test_hash_and_compare(self):
        (self.ws / "a.txt").write_text("hello", encoding="utf-8")
        (self.ws / "b.txt").write_text("hello", encoding="utf-8")
        (self.ws / "c.txt").write_text("world", encoding="utf-8")
        tools = hc.build_tools(self.ws, hc.CloudBridge(self.ws))
        get = lambda n: next(t for t in tools if getattr(t, "name", "") == n)
        h = get("hash_file").invoke({"path": "a.txt"})
        self.assertTrue(h["ok"])
        self.assertEqual(len(h["hash"]), 64)
        self.assertTrue(get("compare_files").invoke(
            {"path_a": "a.txt", "path_b": "b.txt"})["same"])
        self.assertFalse(get("compare_files").invoke(
            {"path_a": "a.txt", "path_b": "c.txt"})["same"])

    def test_forbidden_env_cannot_be_hashed(self):
        (self.ws / ".env").write_text("SECRET=x", encoding="utf-8")
        tools = hc.build_tools(self.ws, hc.CloudBridge(self.ws))
        h = next(t for t in tools if getattr(t, "name", "") == "hash_file")
        self.assertFalse(h.invoke({"path": ".env"})["ok"])


class SessionTests(Base):
    def test_append_load_search_and_sqlite(self):
        sid = self.store.active_id()
        self.store.append_messages([
            HumanMessage(content="needle in history"),
            AIMessage(content="answer"),
            ToolMessage(content="tool result needle", tool_call_id="c1",
                        name="read_file"),
        ], sid)
        msgs = self.store.load_messages(sid)
        self.assertEqual(len(msgs), 3)
        hits = self.store.search_records("needle", sid=sid)
        self.assertGreaterEqual(len(hits), 2)
        self.assertTrue(lh_db.db_path(self.ws).exists())
        rows = lh_db.load_message_rows(lh_db.connect(self.ws), sid)
        self.assertEqual(len(rows), 3)

    def test_clear_removes_sqlite_messages(self):
        sid = self.store.active_id()
        self.store.append_messages([HumanMessage(content="x")], sid)
        self.store.clear_messages(sid)
        rows = lh_db.load_message_rows(lh_db.connect(self.ws), sid)
        self.assertEqual(len(rows), 0)

    def test_history_tool_result_cap(self):
        sid = self.store.active_id()
        self.store.append_messages([
            HumanMessage(content="find needle"),
            ToolMessage(content="needle " + ("data " * 200),
                        tool_call_id="c1", name="read_file"),
        ], sid)
        tools = hc.build_tools(self.ws, hc.CloudBridge(self.ws),
                               sessions=self.store, allow_history=True,
                               history_tool_max=50)
        get = lambda n: next(t for t in tools if getattr(t, "name", "") == n)
        r = get("search_history").invoke({"query": "needle"})
        self.assertIn("tool result truncated at 50", r["content"])
        full = get("read_history").invoke({"seq_from": 1, "seq_to": 2})
        self.assertNotIn("tool result truncated", full["content"])


class AuditTests(Base):
    def test_audit_chain_in_sqlite(self):
        a = get_audit(self.ws)
        a.log("test.one", data={"n": 1})
        a.log("test.two", data={"n": 2})
        v = verify_chain(self.ws)
        self.assertTrue(v["ok"], v)
        ev = read_events(self.ws, 10)
        self.assertEqual([e["event"] for e in ev], ["test.one", "test.two"])

    def test_audit_import_from_jsonl(self):
        a = get_audit(self.ws)
        a.log("old.one")
        (self.ws / "harness.db").unlink()
        import audit_log
        audit_log._AUDITORS.clear()
        a2 = get_audit(self.ws)
        self.assertTrue(verify_chain(self.ws)["ok"])
        self.assertEqual(len(read_events(self.ws, 5)), 1)


class ErrorRouteTests(Base):
    def test_error_and_info_go_to_different_files(self):
        error_log.report_error("test", "info", level="info")
        error_log.report_error("test", "boom", RuntimeError("bad"), level="error")
        errors = (self.ws / "logs/errors.jsonl").read_text(encoding="utf-8")
        self.assertIn("boom", errors)
        self.assertNotIn('"operation": "info"', errors)
        self.assertTrue((self.ws / "logs/harness.log").exists())


class ContextHelperTests(unittest.TestCase):
    def test_safe_tail_start_aligns_tool_group(self):
        class M:
            def __init__(self, t): self.type = t
        msgs = [M("human"), M("ai"), M("tool"), M("tool"), M("ai")]
        self.assertEqual(hc._safe_tail_start(msgs, 2), 1)
        self.assertEqual(hc._safe_tail_start(msgs, 4), 4)

    def test_unreadable_placeholder_has_format(self):
        raw = json.dumps({"ok": True, "path": "a/shot.png",
                          "content": "PNG" + "\ufffd" * 100},
                         ensure_ascii=False)
        ph = hc._unreadable_placeholder(raw)
        self.assertIn("PNG image", ph)
        self.assertIn(".png", ph)

    def test_tool_detail_is_not_raw_json(self):
        if _SKIP_GUI:
            self.skipTest("HARNESS_SKIP_GUI=1")
        try:
            import harness_gui as hg
        except Exception as e:
            self.skipTest(f"GUI module unavailable: {e}")
        result = json.dumps({"ok": True, "hits": [
            {"file": "a.framework/x", "line": 3, "text": "\x00\x00abc"}]})
        text = hg._tool_detail_text({"query": "x"}, result)
        self.assertIn("hits: 1", text)
        self.assertIn("bundle", text)
        self.assertNotIn("\\u0000", text)


class GuiSmokeTests(unittest.TestCase):
    def test_windowed_chat_and_toggle_geometry(self):
        if _SKIP_GUI:
            self.skipTest("HARNESS_SKIP_GUI=1")
        try:
            import tkinter as tk
            import harness_gui as hg
        except Exception as e:
            self.skipTest(f"tk unavailable: {e}")
        try:
            root = tk.Tk()
        except Exception as e:
            self.skipTest(f"no display: {e}")
        ws = pathlib.Path(tempfile.mkdtemp(prefix="lh_gui_"))
        agent = hc.Agent(ws, hc.LocalConfig())
        msgs = []
        for i in range(20):
            msgs.append(HumanMessage(content=f"q{i} " + "x" * 40))
            msgs.append(AIMessage(content=f"a{i} " + "y" * 40))
        msgs += [
            AIMessage(content="", tool_calls=[
                {"name": "read_file", "args": {"path": "a"}, "id": "c1"},
                {"name": "read_file", "args": {"path": "b"}, "id": "c2"}]),
            ToolMessage(content="r" * 100, tool_call_id="c1", name="read_file"),
            ToolMessage(content="s" * 100, tool_call_id="c2", name="read_file"),
        ]
        agent.history = msgs
        try:
            gui = hg.HarnessGUI(root, agent, ws, env_path=None)
            gui._ui_no_session = False
            gui._reload_chat()
            deadline = time.time() + 5
            while gui._chat_loading and time.time() < deadline:
                root.update()
                time.sleep(0.005)
            self.assertFalse(gui._chat_loading)
            self.assertGreater(len(gui._tool_blocks), 0)
            # 子工具标题默认不创建
            self.assertEqual(sum(1 for i in gui._tool_blocks.values()
                                 if i.get("hdr_inserted")), 0)
            g = gui._tool_group
            self.assertIsNotNone(g)
            gui._toggle_tool_group(g)
            root.update()
            headers = [i for i in gui._tool_blocks.values()
                       if i.get("group_det") == g["det"] and i.get("hdr_inserted")]
            self.assertGreaterEqual(len(headers), 2)
            key = next(k for k, i in gui._tool_blocks.items()
                       if i.get("group_det") == g["det"])
            gui._toggle_tool_block(key)
            root.update()
            info = gui._tool_blocks[key]
            self.assertTrue(gui.chat.tag_ranges(info["det"]))
            gui.chat.see(gui.chat.tag_ranges(info["det"])[0])
            root.update()
            hb = gui.chat.bbox(gui.chat.tag_ranges(info["hdr"])[0])
            db = gui.chat.bbox(gui.chat.tag_ranges(info["det"])[0])
            self.assertIsNotNone(hb)
            self.assertIsNotNone(db)
            self.assertGreater(db[0], hb[0])
            self.assertEqual(gui.chat.xview(), (0.0, 1.0))
        finally:
            try:
                root.destroy()
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
