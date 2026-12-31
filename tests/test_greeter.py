"""DeskGreeter 全量单元测试与静态规范红线检查。

纯 Python 标准库 unittest，零第三方依赖。
覆盖模块：
1. storage：4 表 CRUD、关键词检索、今日统计、UTF-8 BOM CSV 导出（含公式注入防护）
2. presets：4 套行业预设完整性与 apply_preset 字段校验
3. notifier：4 类 webhook payload 构造（mock HTTP）、60s 防刷屏限流、bypass_cooldown=True、URL 脱敏
4. o5_config_gen：保留已有 apiKey、5 个 HTTP 工具 schema 完整、taskPrompt 防胡报价红线、
   ACTIVE 态 safe_sync 延迟到 pending_sync、原子写入
5. ocr_importer：围栏/导语剥离解析、嵌套对象解析、缺 Key 与异常脱敏报错
6. web_server：本地临时端口启动真实 ThreadingHTTPServer，端到端 HTTP 测试
   /、/api/state、/api/settings、/api/catalog、/api/qrcode、/api/qrcode.png、
   /api/leads/export.csv、/api/notify/test 以及 5 个 /api/tools/*
   （含 save_lead 联动 notify、end_session 回调触发、畸形 JSON 返回 400）
7. guard_logic：近距阈值、停留计时、单帧/双帧抖动容错、过道远距不触发、冷却期不重触发、手动触发
8. supervisor：mock 子进程验证 cam 释放顺序、静音 35s 超时 SIGTERM、180s 硬上限、
   401 快速退回、end_session 3s 延时退出、SIGKILL 兜底
9. board_ui / main.BusyLock：无 maix 安全 import、热区命中、状态文案、BusyLock 原子锁
10. static checks：无 Emoji、零第三方强依赖、deploy.sh 语法正确且无硬编码密码/Key
"""

from __future__ import annotations

import ast
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from greeter import (
    board_ui,
    guard_logic,
    notifier as notifier_mod,
    o5_config_gen,
    ocr_importer,
    presets,
    storage as storage_mod,
    supervisor as supervisor_mod,
    web_server,
)
import main as main_mod

# 1x1 合法 PNG 测试数据（用于二维码上传 E2E 测试）
MINIMAL_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class FakeClock:
    """可控单调时钟，用于确定性测试限流、停留与超时逻辑。"""

    def __init__(self, start: float = 100.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class FakeProcess:
    """模拟 subprocess.Popen 的最小实现，用于 O5Supervisor 纯单测。"""

    def __init__(self, exit_on_terminate: bool = True, terminate_code: int = -15) -> None:
        self.exit_on_terminate = exit_on_terminate
        self.terminate_code = terminate_code
        self.returncode: Optional[int] = None
        self.events: List[str] = []

    def poll(self) -> Optional[int]:
        return self.returncode

    def terminate(self) -> None:
        self.events.append("terminate")
        if self.exit_on_terminate:
            self.returncode = self.terminate_code

    def send_signal(self, sig: int) -> None:
        self.events.append(f"signal:{sig}")
        if self.exit_on_terminate:
            self.returncode = -sig

    def kill(self) -> None:
        self.events.append("kill")
        self.returncode = -9

    def wait(self, timeout: Optional[float] = None) -> int:
        self.events.append("wait")
        if self.returncode is None:
            raise subprocess.TimeoutExpired(cmd="o5-harness-rs", timeout=timeout or 0)
        return self.returncode


class TestStorage(unittest.TestCase):
    """storage.py：4 表 CRUD、检索、统计与 CSV 导出测试。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "greeter.db"
        self.store = storage_mod.GreeterStorage(self.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def test_settings_crud(self) -> None:
        self.assertIsNone(self.store.get_setting("shop_name"))
        self.assertEqual(self.store.get_setting("shop_name", "默认店"), "默认店")

        self.store.set_setting("shop_name", "星火咖啡")
        self.store.set_setting("auto_sync", True)
        self.store.set_setting("faq", [{"q": "营业时间", "a": "9点到21点"}])
        self.assertEqual(self.store.get_setting("shop_name"), "星火咖啡")
        self.assertEqual(self.store.get_setting("auto_sync"), "true")
        self.assertIn("营业时间", self.store.get_setting("faq"))

        self.store.update_settings({"voice": "builtin:zh-female-bright", "output_volume": 75})
        all_s = self.store.get_all_settings()
        self.assertEqual(all_s["voice"], "builtin:zh-female-bright")
        self.assertEqual(all_s["output_volume"], "75")

        self.assertTrue(self.store.delete_setting("shop_name"))
        self.assertFalse(self.store.delete_setting("shop_name"))
        self.assertIsNone(self.store.get_setting("shop_name"))

    def test_catalog_crud_and_search(self) -> None:
        item1 = self.store.add_catalog_item(
            name="招牌拿铁",
            aliases="Latte,奶咖",
            category="意式咖啡",
            price="28元",
            stock_status="in_stock",
            highlights="坚果黑巧风味",
        )
        item2 = self.store.add_catalog_item(
            name="冰美式",
            aliases="黑咖,美式咖啡",
            category="意式咖啡",
            price="20元",
            stock_status="in_stock",
            highlights="明亮柑橘",
            enabled=False,
        )
        self.assertEqual(self.store.get_catalog_item(item1["id"])["name"], "招牌拿铁")
        self.assertEqual(len(self.store.list_catalog_items(enabled_only=True)), 1)
        self.assertEqual(len(self.store.list_catalog_items(enabled_only=False)), 2)

        updated = self.store.update_catalog_item(item1["id"], price="30元", stock_status="low_stock")
        self.assertEqual(updated["price"], "30元")
        self.assertEqual(updated["stock_status"], "紧张")

        # 检索覆盖 name / aliases / category / highlights
        self.assertEqual(len(self.store.search_catalog("Latte")), 1)
        self.assertEqual(len(self.store.search_catalog("坚果")), 1)
        self.assertEqual(len(self.store.search_catalog("意式咖啡", enabled_only=True)), 1)
        self.assertEqual(len(self.store.search_catalog("意式咖啡", enabled_only=False)), 2)
        self.assertEqual(len(self.store.search_catalog("不存在商品")), 0)

        # 多词 AND 为空时回退 OR 命中（仅返回库内真实商品）
        self.store.add_catalog_item(
            name="便携保温杯",
            aliases="水杯,随行杯",
            category="日用",
            price="89元",
            highlights="哑光质感",
        )
        or_hits = self.store.search_catalog("黑色 保温杯")
        self.assertEqual(len(or_hits), 1)
        self.assertEqual(or_hits[0]["name"], "便携保温杯")
        self.assertNotIn("_match_count", or_hits[0])

        self.assertTrue(self.store.delete_catalog_item(item2["id"]))
        self.assertIsNone(self.store.get_catalog_item(item2["id"]))

        with self.assertRaises(ValueError):
            self.store.add_catalog_item(name="   ")

    def test_catalog_image_path_migration_and_crud(self) -> None:
        import sqlite3

        old_db = Path(self.tmpdir.name) / "legacy.db"
        conn = sqlite3.connect(str(old_db))
        conn.execute(
            """
            CREATE TABLE catalog_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                aliases TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT '',
                price TEXT NOT NULL DEFAULT '',
                stock_status TEXT NOT NULL DEFAULT 'in_stock',
                highlights TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO catalog_items (name, price, updated_at) VALUES ('旧商品', '5元', '2026-01-01T00:00:00')"
        )
        conn.commit()
        conn.close()

        migrated = storage_mod.GreeterStorage(old_db)
        try:
            items = migrated.list_catalog_items()
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["image_path"], "")
            created = migrated.add_catalog_item(name="新商品", price="12元", image_path="/tmp/a.png")
            self.assertEqual(created["image_path"], "/tmp/a.png")
            updated = migrated.update_catalog_item(created["id"], image_path="/tmp/b.png")
            self.assertEqual(updated["image_path"], "/tmp/b.png")
        finally:
            migrated.close()

    def test_sessions_leads_stats_and_csv(self) -> None:
        today = storage_mod._today_str()
        s1 = self.store.create_session(trigger_type="vision_auto", started_at=f"{today}T10:00:00")
        ended = self.store.end_session(
            s1["id"],
            end_reason="end_session_tool",
            summary="咨询拿铁价格",
            ended_at=f"{today}T10:00:45",
        )
        self.assertEqual(ended["duration_sec"], 45.0)
        self.assertEqual(len(self.store.list_recent_sessions()), 1)

        lead = self.store.add_lead(
            visitor_name="=张三",
            contact="13800001111",
            intent="预订20杯咖啡",
            urgency="high",
            session_id=s1["id"],
            created_at=f"{today}T10:01:00",
        )
        self.assertFalse(lead["notified"])
        updated = self.store.update_lead_notification(lead["id"], True, "feishu")
        self.assertTrue(updated["notified"])
        self.assertEqual(updated["notify_channel"], "feishu")

        stats = self.store.get_today_stats(date_str=today)
        self.assertEqual(stats["sessions_count"], 1)
        self.assertEqual(stats["avg_duration_sec"], 45.0)
        self.assertEqual(stats["leads_count"], 1)
        self.assertEqual(stats["notified_leads_count"], 1)
        self.assertEqual(stats["trigger_breakdown"].get("vision_auto"), 1)

        csv_out = Path(self.tmpdir.name) / "leads.csv"
        csv_text = self.store.export_leads_csv(output_path=csv_out)
        self.assertTrue(csv_text.startswith("\ufeff"))
        self.assertIn("'=张三", csv_text)  # CSV 公式注入防护
        self.assertIn("13800001111", csv_text)
        self.assertTrue(csv_out.read_bytes().startswith(b"\xef\xbb\xbf"))


class TestPresets(unittest.TestCase):
    """presets.py：4 套行业预设完整性与 apply_preset 校验。"""

    def test_four_presets_complete(self) -> None:
        items = presets.list_presets()
        self.assertEqual(len(items), 5)
        self.assertEqual(items[0]["id"], "smart_home")
        ids = {p["id"] for p in items}
        self.assertEqual(ids, {"smart_home", "retail", "cafe", "studio", "study_clinic"})

        required_keys = {
            "id",
            "label",
            "shop_name",
            "welcome_message",
            "status_label",
            "business_hours",
            "voice",
            "faq",
            "sample_catalog",
        }
        for p in items:
            self.assertTrue(required_keys.issubset(p.keys()), f"preset {p.get('id')} 缺少字段")
            self.assertEqual(p["voice"], "builtin:zh-female-bright")
            self.assertGreaterEqual(len(p["faq"]), 1)
            self.assertGreaterEqual(len(p["sample_catalog"]), 1)

    def test_apply_preset_updates_settings_and_catalog(self) -> None:
        store = storage_mod.GreeterStorage(":memory:")
        try:
            res = presets.apply_preset(store, "cafe", replace_catalog=True)
            self.assertEqual(res["preset_id"], "cafe")
            self.assertTrue(res["catalog_replaced"])
            self.assertGreaterEqual(res["catalog_count"], 1)
            self.assertEqual(store.get_setting("preset_id"), "cafe")
            self.assertGreaterEqual(len(store.list_catalog_items()), 1)

            with self.assertRaises(ValueError):
                presets.apply_preset(store, "unknown_industry")
        finally:
            store.close()


class TestNotifier(unittest.TestCase):
    """notifier.py：4 类 payload、60s 限流、bypass_cooldown、URL 脱敏测试。"""

    def test_four_channel_payloads(self) -> None:
        p_feishu = notifier_mod.build_payload("feishu", "标题", "内容", urgency="urgent")
        self.assertEqual(p_feishu["msg_type"], "text")
        self.assertIn("[紧急]", p_feishu["content"]["text"])

        p_wecom = notifier_mod.build_payload("wecom", "标题", "内容", urgency="high")
        self.assertEqual(p_wecom["msgtype"], "text")
        self.assertIn("[高]", p_wecom["text"]["content"])

        p_ding = notifier_mod.build_payload("dingtalk", "标题", "内容", urgency="normal")
        self.assertEqual(p_ding["msgtype"], "text")
        self.assertIn("[常规]", p_ding["text"]["content"])

        p_hook = notifier_mod.build_payload(
            "webhook", "标题", "内容", urgency="low", metadata={"lead_id": 7}
        )
        self.assertEqual(p_hook["title"], "标题")
        self.assertEqual(p_hook["urgency"], "low")
        self.assertEqual(p_hook["metadata"], {"lead_id": 7})

    def test_cooldown_and_bypass(self) -> None:
        clock = FakeClock(100.0)
        calls: List[Tuple[str, Dict[str, Any]]] = []

        def fake_sender(url: str, payload: Dict[str, Any], timeout: float) -> Tuple[int, str]:
            calls.append((url, payload))
            return 200, '{"code": 0}'

        n = notifier_mod.Notifier(cooldown_seconds=60.0, clock=clock, http_sender=fake_sender)
        url = "https://open.feishu.cn/open-apis/bot/v2/hook/secret-token-123456"

        ok1, ch1, _ = n.send("feishu", url, "新留资", "张三来访", key="lead:138")
        self.assertTrue(ok1)
        self.assertEqual(ch1, "feishu")
        self.assertEqual(len(calls), 1)

        # 60 秒内同类请求应被限流
        clock.advance(20.0)
        ok2, _, detail2 = n.send("feishu", url, "新留资", "张三来访", key="lead:138")
        self.assertFalse(ok2)
        self.assertIn("限流", detail2)
        self.assertEqual(len(calls), 1)

        # bypass_cooldown=True 应绕过限流
        ok3, _, _ = n.send("feishu", url, "测试", "绕过限流", key="lead:138", bypass_cooldown=True)
        self.assertTrue(ok3)
        self.assertEqual(len(calls), 2)

        # 超过 60 秒后允许再次发送
        clock.advance(41.0)
        ok4, _, _ = n.send("feishu", url, "新留资", "再次来访", key="lead:138")
        self.assertTrue(ok4)
        self.assertEqual(len(calls), 3)

    def test_error_redacts_webhook_url(self) -> None:
        secret = "SUPER_SECRET_TOKEN_XYZ9876"
        url = f"https://oapi.dingtalk.com/robot/send?access_token={secret}"

        def failing_sender(_url: str, _payload: Dict[str, Any], _timeout: float) -> Tuple[int, str]:
            raise RuntimeError(f"Connection failed for {url}")

        n = notifier_mod.Notifier(http_sender=failing_sender)
        ok, ch, detail = n.send("dingtalk", url, "测试", "失败脱敏")
        self.assertFalse(ok)
        self.assertEqual(ch, "dingtalk")
        self.assertNotIn(secret, detail)
        self.assertNotIn(url, detail)
        self.assertIn("***", detail)


class TestO5ConfigGen(unittest.TestCase):
    """o5_config_gen.py：保留 apiKey、5 工具 schema、防胡报价、safe_sync 与原子写入。"""

    def test_build_preserves_api_key_and_five_tools(self) -> None:
        existing = {
            "apiKey": "map-secret-keep-me",
            "deviceId": "cam-001",
            "foreground": {"customFlag": True},
        }
        settings = {
            "shop_name": "测试门店",
            "voice": "builtin:zh-female-bright",
            "output_volume": 85,
            "business_hours": "09:00-21:00",
        }
        cfg = o5_config_gen.build_o5_config(
            settings=settings,
            existing_config=existing,
            example_path="/nonexistent/config.example.json",
        )
        self.assertEqual(cfg["apiKey"], "map-secret-keep-me")
        self.assertEqual(cfg["deviceId"], "cam-001")
        self.assertEqual(cfg["foreground"]["mode"], "omni")
        self.assertEqual(cfg["foreground"]["omniMode"], "video")
        self.assertEqual(cfg["foreground"]["protocolVersion"], "5")
        self.assertTrue(cfg["foreground"]["autoStartSession"])
        self.assertEqual(cfg["foreground"]["voice"], "builtin:zh-female-bright")
        self.assertEqual(cfg["audio"]["outputVolume"], 85)
        self.assertEqual(cfg["audio"]["echoMode"], "swref_axfixed")
        self.assertEqual(cfg["audio"]["gateTailMs"], 200)
        self.assertEqual(cfg["audio"]["micDuckWhilePlaying"], 1.0)
        self.assertIs(cfg["audio"]["nearAgc"], True)
        self.assertEqual(cfg["audio"]["inputVolume"], 85)

        prompt = cfg["foreground"]["taskPrompt"]
        self.assertIn("lookup_catalog", prompt)
        self.assertIn("禁止胡报价", prompt)
        self.assertIn("严禁猜测", prompt)
        self.assertIn("2 到 3 句", prompt)
        self.assertIn("立刻停止介绍旧商品", prompt)

        tools = cfg["tools"]["custom"]["http"]
        self.assertEqual(len(tools), 7)
        names = {t["name"] for t in tools}
        self.assertEqual(
            names,
            {
                "lookup_catalog",
                "get_shop_info",
                "save_lead",
                "notify_owner",
                "end_session",
                "run_shop_scene",
                "demo_lighting",
            },
        )
        tool_by_name = {t["name"]: t for t in tools}
        for tool in tools:
            self.assertTrue(tool["url"].startswith("http://127.0.0.1:8088/api/tools/"))
            self.assertIs(tool["foreground"], True)
            self.assertIs(tool["background"], False)
            self.assertIsInstance(tool["timeoutSeconds"], int)
            self.assertNotIn("method", tool)
            self.assertNotIn("timeoutMs", tool)
            self.assertIn("parameters", tool)
            self.assertEqual(tool["parameters"]["type"], "object")
        self.assertEqual(tool_by_name["save_lead"]["parameters"]["required"], ["intent"])
        self.assertEqual(
            tool_by_name["notify_owner"]["parameters"]["properties"]["urgency"]["enum"],
            ["normal", "urgent"],
        )
        self.assertNotIn("mcp", cfg["tools"])
        self.assertIn("mcp", cfg["tools"]["custom"])

    def test_safe_sync_defers_when_active_and_writes_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "o5_config.json"
            target.write_text(json.dumps({"apiKey": "keep-123"}), encoding="utf-8")
            store = storage_mod.GreeterStorage(":memory:")
            try:
                # ACTIVE 态：延迟到 pending_sync，不修改目标文件
                res_active = o5_config_gen.safe_sync(
                    active=True,
                    settings={"shop_name": "延迟店"},
                    target_path=target,
                    example_path="/nonexistent/example.json",
                    storage=store,
                )
                self.assertFalse(res_active["synced"])
                self.assertTrue(res_active["pending_sync"])
                self.assertTrue(o5_config_gen.is_pending_sync(storage=store))
                on_disk = json.loads(target.read_text(encoding="utf-8"))
                self.assertNotIn("foreground", on_disk)

                # 非 ACTIVE 态补写：保留 apiKey 并清理 pending_sync
                res_flush = o5_config_gen.flush_pending_sync(
                    active=False,
                    settings={"shop_name": "正式店"},
                    target_path=target,
                    example_path="/nonexistent/example.json",
                    storage=store,
                )
                self.assertTrue(res_flush["synced"])
                self.assertFalse(res_flush["pending_sync"])
                self.assertFalse(o5_config_gen.is_pending_sync(storage=store))
                updated = json.loads(target.read_text(encoding="utf-8"))
                self.assertEqual(updated["apiKey"], "keep-123")
                self.assertIn("正式店", updated["foreground"]["taskPrompt"])
            finally:
                store.close()


class TestOcrImporter(unittest.TestCase):
    """ocr_importer.py：围栏/导语剥离解析、异常与缺 Key 脱敏报错。"""

    def test_parse_with_fence_and_preamble(self) -> None:
        raw = (
            "<think>先分析图片里的[菜单]内容 {draft}</think>\n"
            "好的，已为您识别图片中的价目表如下：\n"
            "```json\n"
            '[{"name": "拿铁", "aliases": ["Latte", "奶咖"], "category": "咖啡", '
            '"price": 26, "stock_status": "in_stock", "highlights": ["冷热可选"]}]\n'
            "```\n"
            "请核对后使用。"
        )
        items = ocr_importer.parse_ocr_response(raw)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], "拿铁")
        self.assertEqual(items[0]["aliases"], "Latte,奶咖")
        self.assertEqual(items[0]["price"], "26元")
        self.assertEqual(items[0]["stock_status"], "在售")

    def test_parse_wrapped_object(self) -> None:
        raw = '结果：{"items": [{"name": "美式", "price": "20元", "stock_status": "sold_out"}]}'
        items = ocr_importer.parse_ocr_response(raw)
        self.assertEqual(items[0]["name"], "美式")
        self.assertEqual(items[0]["stock_status"], "售罄")

    def test_missing_key_and_secret_redaction(self) -> None:
        self.assertEqual(ocr_importer.DEFAULT_OCR_MODEL, "MiniCPM-V-4.7-35B-A3B")
        with mock.patch.dict(os.environ, {"MODELBEST_API_KEY": ""}, clear=False):
            res = ocr_importer.import_catalog_from_image(
                base64.b64encode(MINIMAL_PNG_BYTES).decode("ascii"),
                api_key="",
            )
        self.assertFalse(res["ok"])
        self.assertIn("MODELBEST_API_KEY", res["error"])

        secret_key = "sk-verysecretvalue1234567890"
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=RuntimeError(f"auth failed with Bearer {secret_key}"),
        ):
            res2 = ocr_importer.import_catalog_from_image(
                base64.b64encode(MINIMAL_PNG_BYTES).decode("ascii"),
                api_key=secret_key,
            )
        self.assertFalse(res2["ok"])
        self.assertNotIn(secret_key, res2["error"])
        self.assertIn("***", res2["error"])

    def test_synthesize_speech_wav_sse_and_header_fix(self) -> None:
        # 构造流式 WAV（RIFF size 与 data size 均为 0xFFFFFFFF）经 SSE 分片返回
        streaming_header = (
            b"RIFF\xff\xff\xff\xffWAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00"
            b"\x80\x3e\x00\x00\x00\x7d\x00\x00\x02\x00\x10\x00data\xff\xff\xff\xff"
        )
        pcm_chunk = b"\x01\x02" * 16
        sse_body = (
            "event: speech.audio.delta\n"
            f'data: {{"type":"speech.audio.delta","audio":"{base64.b64encode(streaming_header).decode()}"}}\n\n'
            "event: speech.audio.delta\n"
            f'data: {{"type":"speech.audio.delta","audio":"{base64.b64encode(pcm_chunk).decode()}"}}\n\n'
            "event: speech.audio.done\n"
            'data: {"type":"speech.audio.done"}\n\n'
        ).encode("utf-8")

        def fake_tts_sender(url, body, headers, timeout):
            self.assertTrue(url.endswith("/audio/speech"))
            self.assertEqual(body["model"], "VoxCPM2")
            self.assertEqual(body["voice"], "default")
            self.assertEqual(body["response_format"], "wav")
            return 200, "text/event-stream", sse_body

        res = ocr_importer.synthesize_speech_wav(
            "您好，欢迎光临。",
            api_key="sk-test-tts",
            http_sender=fake_tts_sender,
        )
        self.assertTrue(res["ok"])
        wav = res["audio_bytes"]
        self.assertTrue(wav.startswith(b"RIFF"))
        self.assertEqual(len(wav), len(streaming_header) + len(pcm_chunk))
        # 验证 RIFF 与 data 块长度已修补为真实字节数（不再是 0xFFFFFFFF）
        self.assertEqual(int.from_bytes(wav[4:8], "little"), len(wav) - 8)
        self.assertEqual(int.from_bytes(wav[40:44], "little"), len(pcm_chunk))

    def test_chat_reception_reply_strips_think(self) -> None:
        def fake_chat_sender(url, body, headers, timeout):
            self.assertTrue(url.endswith("/chat/completions"))
            self.assertEqual(body["model"], "MiniCPM5-15B-A2.5B")
            resp = {
                "choices": [
                    {"message": {"content": "<think>核对标价45元</think>\n这款磁吸手机支架标价45元，目前库存紧张哦。"}}
                ]
            }
            return 200, json.dumps(resp, ensure_ascii=False)

        res = ocr_importer.chat_reception_reply(
            user_text="磁吸手机支架多少钱？",
            shop_info={"shop_name": "Aqara智能家居门店", "open_hours": "10:00-21:00"},
            matched_items=[{"name": "磁吸手机支架", "price": "45元", "stock_status": "紧张"}],
            api_key="sk-test-chat",
            http_sender=fake_chat_sender,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["reply"], "这款磁吸手机支架标价45元，目前库存紧张哦。")

    def test_chat_reception_reply_anchors_visual_context(self) -> None:
        captured: Dict[str, Any] = {}

        def fake_chat_sender(url, body, headers, timeout):
            captured["messages"] = body["messages"]
            resp = {
                "choices": [
                    {"message": {"content": "您展示的这款磁吸手机支架店内标价45元，目前库存紧张。"}}
                ]
            }
            return 200, json.dumps(resp, ensure_ascii=False)

        res = ocr_importer.chat_reception_reply(
            user_text="这个有吗",
            shop_info={"shop_name": "Aqara智能家居门店"},
            matched_items=[{"name": "磁吸手机支架", "price": "45元", "stock_status": "紧张"}],
            visual_desc={
                "name": "手机无线充电器支架",
                "highlights": "银灰色金属质感底座，黑色圆形充电面，L型立式设计",
            },
            api_key="sk-test-chat",
            http_sender=fake_chat_sender,
        )
        self.assertTrue(res["ok"])
        sys_msg = captured["messages"][0]["content"]
        user_msg = captured["messages"][-1]["content"]
        self.assertIn("严禁反问", sys_msg)
        self.assertIn("手机无线充电器支架", user_msg)

    def test_ambiguous_visual_match_asks_for_exact_model(self) -> None:
        ceiling_items = [
            {"name": "Aqara 幻彩吸顶灯T1", "aliases": "白色 32W", "price": "499元/Pcs", "stock_status": "在售"},
            {"name": "万象天镜吸顶灯V1", "aliases": "圆形 60W", "price": "1899元/个", "stock_status": "在售"},
            {"name": "Aqara云熙吸顶灯 D1S（白）", "aliases": "40W,D1S", "price": "469元/个", "stock_status": "在售"},
        ]
        self.assertTrue(ocr_importer.is_ambiguous_visual_match("这个有吗", "圆形吸顶灯", ceiling_items))
        self.assertFalse(ocr_importer.is_ambiguous_visual_match("这个D1S有吗", "圆形吸顶灯", ceiling_items))

        captured: Dict[str, Any] = {}

        def fake_chat_sender(url, body, headers, timeout):
            captured["messages"] = body["messages"]
            resp = {
                "choices": [
                    {"message": {"content": "我们库里有几种不同类型的相似吸顶灯，您方便看一下具体型号告诉我，我帮您查吗？"}}
                ]
            }
            return 200, json.dumps(resp, ensure_ascii=False)

        res = ocr_importer.chat_reception_reply(
            user_text="这个有吗",
            shop_info={"shop_name": "Aqara智能家居门店"},
            matched_items=ceiling_items,
            visual_desc={"name": "圆形吸顶灯", "highlights": "白色圆形吸顶灯"},
            api_key="sk-test-chat",
            http_sender=fake_chat_sender,
        )
        self.assertTrue(res["ok"])
        self.assertIn("严禁随机挑选其中一款", captured["messages"][0]["content"])
        self.assertIn("切勿随机挑一款报价", captured["messages"][-1]["content"])

        fallback_reply = web_server._build_simulated_reply({"name": "圆形吸顶灯"}, ceiling_items)
        self.assertIn("具体型号", fallback_reply)
        self.assertNotIn("499元", fallback_reply)

    def test_vision_match_synonym_product_without_false_positive(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            st = storage_mod.GreeterStorage(Path(tmpdir) / "vision.db")
            st.add_catalog_item(
                name="G4门铃支架",
                aliases="白色",
                category="配件",
                price="49元/个",
                stock_status="在售",
                highlights="规格：白色",
            )
            target = st.add_catalog_item(
                name="磁吸手机支架",
                aliases="手机支架,磁吸支架,桌面支架",
                category="数码配件",
                price="45元",
                stock_status="紧张",
                highlights="灰色金属材质,圆形黑色磁吸面,L型立式结构,简约设计",
            )
            hits, _ = web_server._match_catalog_from_vision(
                st,
                {
                    "name": "手机无线充电器支架",
                    "aliases": "",
                    "highlights": "银灰色金属质感底座，黑色圆形充电面，L型立式设计，简约现代风格",
                },
                limit=5,
            )
            self.assertTrue(hits)
            self.assertEqual(hits[0]["id"], target["id"])
            self.assertEqual(len(hits), 1)

            # 不相干商品（仅泛色词重合）不得误命中
            miss_hits, _ = web_server._match_catalog_from_vision(
                st,
                {
                    "name": "黑色保温杯",
                    "aliases": "水杯",
                    "highlights": "黑色,金属材质,简约设计",
                },
                limit=5,
            )
            self.assertEqual(miss_hits, [])
            st.close()

    def test_speech_search_curtain_motors_excludes_accessories(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            st = storage_mod.GreeterStorage(Path(tmpdir) / "curtain.db")
            st.add_catalog_item(name="窗帘轨道", aliases="3米", category="配件", price="597元/根")
            st.add_catalog_item(name="A1窗帘电机配件", aliases="遥控器", category="配件", price="4元/个")
            st.add_catalog_item(name="窗帘电机C200 传动箱", aliases="白色", category="配件", price="50元/个")
            st.add_catalog_item(name="Aqara 智能窗帘电机 E1", aliases="白色,E1", category="窗帘电机", price="399元/个")
            st.add_catalog_item(name="Aqara 智能窗帘电机 C3（带传动箱）", aliases="白色,C3", category="窗帘电机", price="699元/个")
            st.add_catalog_item(name="智能隐形窗帘电机C200", aliases="白色", category="窗帘电机", price="499元/个")
            st.add_catalog_item(name="风琴智能窗帘电机 C4", aliases="顶装,C4", category="窗帘电机", price="999元/个")

            for query in ("窗帘电机有几种", "电动窗帘电机选哪款？"):
                hits = web_server._search_catalog_from_speech(st, query, limit=12)
                names = [h["name"] for h in hits]
                self.assertEqual(len(hits), 4, f"查询 {query} 应完整命中 4 款电机，实际: {names}")
                self.assertIn("Aqara 智能窗帘电机 C3（带传动箱）", names)
                for bad in ("窗帘轨道", "A1窗帘电机配件", "窗帘电机C200 传动箱"):
                    self.assertNotIn(bad, names)

            # 顾客明确问传动箱时应能查到传动箱
            acc_hits = web_server._search_catalog_from_speech(st, "窗帘电机传动箱多少钱", limit=12)
            self.assertTrue(any("传动箱" in h["name"] for h in acc_hits))
            st.close()

    def test_pushplus_and_serverchan_notify_channels(self) -> None:
        calls: List[Tuple[str, Dict[str, Any]]] = []

        def fake_sender(url: str, payload: Dict[str, Any], timeout: float) -> Tuple[int, str]:
            calls.append((url, payload))
            if "pushplus" in url:
                if payload.get("token") == "bad_token_1234":
                    return 200, json.dumps({"code": 900, "msg": "用户token不存在"})
                return 200, json.dumps({"code": 200, "msg": "请求成功"})
            return 200, json.dumps({"code": 0, "message": ""})

        nt = notifier_mod.Notifier(cooldown_seconds=60.0, http_sender=fake_sender)

        # PushPlus 支持直接填纯 Token
        ok, ch, detail = nt.send(
            channel="pushplus",
            webhook_url="abcd1234efgh5678ijkl9012mnop3456",
            title="[Aqara门店] 顾客留资",
            message="张先生 13800000000 咨询窗帘电机C3",
            urgency="high",
            bypass_cooldown=True,
        )
        self.assertTrue(ok, detail)
        self.assertEqual(ch, "pushplus")
        self.assertEqual(calls[-1][0], notifier_mod.PUSHPLUS_ENDPOINT)
        self.assertEqual(calls[-1][1]["token"], "abcd1234efgh5678ijkl9012mnop3456")
        self.assertIn("[高]", calls[-1][1]["title"])

        # PushPlus 业务失败需返回错误且脱敏 Token
        ok_bad, _, detail_bad = nt.send(
            channel="pushplus",
            webhook_url="bad_token_1234",
            title="测试",
            message="测试",
            bypass_cooldown=True,
        )
        self.assertFalse(ok_bad)
        self.assertIn("900", detail_bad)
        self.assertNotIn("bad_token_1234", detail_bad)

        # Server酱支持直接填纯 SendKey
        ok_sc, ch_sc, detail_sc = nt.send(
            channel="serverchan",
            webhook_url="SCT123456TESTKEY",
            title="[Aqara门店] 测试通知",
            message="内容正文",
            bypass_cooldown=True,
        )
        self.assertTrue(ok_sc, detail_sc)
        self.assertEqual(ch_sc, "serverchan")
        self.assertEqual(calls[-1][0], "https://sctapi.ftqq.com/SCT123456TESTKEY.send")
        self.assertEqual(calls[-1][1]["desp"], "内容正文")

    def test_agenthand_channel_dial_and_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            auth_file = Path(tmpdir) / "agenthand_auth.json"
            auth_file.write_text(
                json.dumps(
                    {
                        "mcp_url": "https://droidpod.example.ts.net/mcp",
                        "token_url": "https://droidpod.example.ts.net/oauth/token",
                        "client_id": "client_test_1",
                        "access_token": "expired_access_secret_tok",
                        "refresh_token": "refresh_secret_tok",
                        "expires_in": 3600,
                        "obtained_at": int(time.time()),
                    }
                ),
                encoding="utf-8",
            )

            seen_requests: List[Tuple[str, Dict[str, str], str]] = []

            def fake_auth_sender(
                url: str,
                body: bytes,
                headers: Dict[str, str],
                _timeout: float,
            ) -> Tuple[int, str]:
                text = body.decode("utf-8")
                seen_requests.append((url, dict(headers), text))
                if url.endswith("/oauth/token"):
                    return 200, json.dumps({"access_token": "fresh_access_secret_tok", "expires_in": 7200})
                if headers.get("Authorization") == "Bearer expired_access_secret_tok":
                    return 401, '{"error":"unauthorized"}'
                return 200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "dialing"}]}})

            nt = notifier_mod.Notifier(
                cooldown_seconds=60.0,
                agenthand_auth_path=auth_file,
                agenthand_sender=fake_auth_sender,
            )
            ok, ch, detail = nt.send(
                channel="agenthand",
                webhook_url="13900009999",
                title="新访客留资：李女士",
                message="联系方式：13800138000\n咨询意向：智能门锁",
                urgency="high",
                key="lead:13800138000",
            )
            self.assertTrue(ok, detail)
            self.assertEqual(ch, "agenthand")
            # 脱敏校验：不得泄露完整号码、尾号或任何 token
            self.assertNotIn("13900009999", detail)
            self.assertNotIn("9999", detail)
            self.assertNotIn("<token:", detail)
            self.assertIn("<redacted>", detail)
            self.assertNotIn("fresh_access_secret_tok", detail)
            self.assertEqual(len(seen_requests), 3)
            dial_payload = json.loads(seen_requests[-1][2])
            self.assertEqual(dial_payload["params"]["name"], "call_dial")
            self.assertEqual(dial_payload["params"]["arguments"]["number"], "13900009999")
            self.assertIn("李女士", dial_payload["params"]["arguments"]["opening"])
            saved = json.loads(auth_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["access_token"], "fresh_access_secret_tok")

    def test_parse_voice_note(self) -> None:
        v1 = ocr_importer.parse_voice_note("这个卖10元")
        self.assertEqual(v1["price"], "10元")
        self.assertEqual(v1["stock_status"], "")

        v2 = ocr_importer.parse_voice_note("冰美式大杯22块5")
        self.assertEqual(v2["price"], "22.5元")

        v3 = ocr_importer.parse_voice_note("这个售罄了")
        self.assertEqual(v3["stock_status"], "售罄")

        v4 = ocr_importer.parse_voice_note("只剩几个，卖15块")
        self.assertEqual(v4["price"], "15元")
        self.assertEqual(v4["stock_status"], "紧张")

    def test_describe_product_from_image(self) -> None:
        b64 = base64.b64encode(MINIMAL_PNG_BYTES).decode("ascii")

        def fake_sender(_url: str, _body: Dict[str, Any], _headers: Dict[str, str], _timeout: int) -> Tuple[int, str]:
            content = (
                "```json\n"
                '{"name": "蓝色小猫发卡", "aliases": "蓝色发卡,小猫发夹,毛绒夹子", '
                '"category": "饰品", "price": "待确认", "stock_status": "在售", '
                '"highlights": "天蓝色绒布材质，立体猫耳造型"}\n'
                "```"
            )
            return 200, json.dumps({"choices": [{"message": {"content": content}}]})

        res = ocr_importer.describe_product_from_image(
            image_base64=b64,
            note="这个卖10元，只剩几个",
            api_key="test-key-1234",
            http_sender=fake_sender,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["item"]["name"], "蓝色小猫发卡")
        # 模型返回 待确认 时应由 parse_voice_note 兜底补齐 10元 与 紧张
        self.assertEqual(res["item"]["price"], "10元")
        self.assertEqual(res["item"]["stock_status"], "紧张")

        # 缺 Key 报错脱敏
        with mock.patch.dict(os.environ, {"MODELBEST_API_KEY": ""}, clear=False):
            err = ocr_importer.describe_product_from_image(image_base64=b64, note="10元", api_key="")
        self.assertFalse(err["ok"])
        self.assertIn("MODELBEST_API_KEY", err["error"])


class TestWebServerE2E(unittest.TestCase):
    """web_server.py：真实 ThreadingHTTPServer 临时端口端到端 HTTP 测试。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmpdir.name)
        self.store = storage_mod.GreeterStorage(self.data_dir / "greeter.db")
        self.sent_notifications: List[Tuple[str, Dict[str, Any]]] = []

        def fake_sender(url: str, payload: Dict[str, Any], _timeout: float) -> Tuple[int, str]:
            self.sent_notifications.append((url, payload))
            return 200, '{"code": 0}'

        self.notifier = notifier_mod.Notifier(cooldown_seconds=60.0, http_sender=fake_sender)
        self.ended_summaries: List[str] = []
        self.sync_calls: List[Dict[str, Any]] = []

        def config_sync_fn(settings: Dict[str, Any]) -> Dict[str, Any]:
            self.sync_calls.append(dict(settings))
            return {"status": "synced", "pending": False}

        self.ctx = web_server.WebAppContext(
            storage=self.store,
            notifier=self.notifier,
            presets_module=presets,
            config_sync_fn=config_sync_fn,
            on_end_session=lambda s: self.ended_summaries.append(s),
            data_dir=self.data_dir,
        )
        self.server = web_server.create_web_server(self.ctx, host="127.0.0.1", port=0)
        self.server.start_background()
        self.base_url = f"http://127.0.0.1:{self.server.bound_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.store.close()
        self.tmpdir.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        data: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, bytes, Dict[str, str]]:
        req = urllib.request.Request(
            url=f"{self.base_url}{path}",
            data=data,
            method=method,
            headers=headers or {},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.read(), dict(exc.headers)

    def _json_post(self, path: str, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        status, raw, _ = self._req(
            "POST",
            path,
            data=body,
            headers={"Content-Type": "application/json"},
        )
        return status, json.loads(raw.decode("utf-8"))

    def test_aqara_preview_http_only(self) -> None:
        self.store.set_setting("shop_status", "营业中")
        web_server.aqara_mcp.save_aqara_config(
            {"enabled": True, "token": "fixture", "mcp_url": "https://mock.invalid", "close_scene_id": "night"},
            self.data_dir / "aqara_mcp.json",
        )
        web_server.aqara_mcp.reset_scene_cooldown()
        status, payload = self._json_post("/api/aqara/test", {"action": "close_shop"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["scene_status"], "preview")
        self.assertEqual(self.store.get_setting("shop_status"), "营业中")
        self.assertNotIn("fixture", str(payload))

    def test_full_http_endpoints(self) -> None:
        # 1. GET /
        st, html_bytes, _ = self._req("GET", "/")
        self.assertEqual(st, 200)
        html = html_bytes.decode("utf-8")
        self.assertIn("DeskGreeter", html)

        # 2. GET /api/state
        st, raw, _ = self._req("GET", "/api/state")
        self.assertEqual(st, 200)
        state = json.loads(raw.decode("utf-8"))
        self.assertTrue(state["ok"])
        self.assertEqual(len(state["presets"]), 5)

        # 3. POST /api/settings -> 触发 safe_sync
        st, res = self._json_post(
            "/api/settings",
            {
                "shop_name": "测试烘焙馆",
                "business_hours": "08:30-20:30",
                "notify_channel": "feishu",
                "feishu_webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/test-hook-1234",
                "output_volume": 75,
            },
        )
        self.assertEqual(st, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(len(self.sync_calls), 1)

        # 4. /api/catalog 增删查
        st, add_res = self._json_post(
            "/api/catalog",
            {
                "name": "手冲耶加雪菲",
                "aliases": "耶加,手冲",
                "category": "咖啡",
                "price": "38元",
                "stock_status": "在售",
                "highlights": "花果香",
            },
        )
        self.assertEqual(st, 200)
        item_id = add_res["id"]

        st, raw, _ = self._req("GET", "/api/catalog?q=" + urllib.parse.quote("耶加"))
        self.assertEqual(st, 200)
        cat = json.loads(raw.decode("utf-8"))
        self.assertEqual(cat["count"], 1)

        # 5. /api/qrcode 与 /api/qrcode.png（合法 PNG + 非法魔数拒绝）
        b64_png = "data:image/png;base64," + base64.b64encode(MINIMAL_PNG_BYTES).decode("ascii")
        st, qr_res = self._json_post("/api/qrcode", {"image_base64": b64_png})
        self.assertEqual(st, 200)
        self.assertTrue(qr_res["ok"])

        st, qr_bytes, _ = self._req("GET", "/api/qrcode.png")
        self.assertEqual(st, 200)
        self.assertEqual(qr_bytes, MINIMAL_PNG_BYTES)

        st, bad_qr = self._json_post(
            "/api/qrcode", {"image_base64": base64.b64encode(b"not-a-png").decode("ascii")}
        )
        self.assertEqual(st, 400)
        self.assertFalse(bad_qr["ok"])

        # 6. 5 个 O5 HTTP 工具
        st, lk = self._json_post("/api/tools/lookup_catalog", {"query": "耶加"})
        self.assertEqual(st, 200)
        self.assertEqual(lk["count"], 1)

        st, info = self._json_post("/api/tools/get_shop_info", {})
        self.assertEqual(st, 200)
        self.assertEqual(info["shop"]["shop_name"], "测试烘焙馆")
        self.assertTrue(info["shop"]["has_owner_qr"])

        st, lead_res = self._json_post(
            "/api/tools/save_lead",
            {"visitor_name": "李四", "contact": "13911112222", "intent": "买豆子"},
        )
        self.assertEqual(st, 200)
        self.assertTrue(lead_res["ok"])
        self.assertTrue(lead_res["notified"])
        self.assertEqual(len(self.sent_notifications), 1)

        st, notify_res = self._json_post(
            "/api/tools/notify_owner",
            {"reason": "访客要找店长", "urgency": "high", "visitor_name": "王五"},
        )
        self.assertEqual(st, 200)
        self.assertTrue(notify_res["ok"])

        st, end_res = self._json_post("/api/tools/end_session", {"summary": "咨询手冲并留资"})
        self.assertEqual(st, 200)
        self.assertEqual(self.ended_summaries, ["咨询手冲并留资"])

        # 7. CSV 导出（UTF-8 BOM）
        st, csv_bytes, _ = self._req("GET", "/api/leads/export.csv")
        self.assertEqual(st, 200)
        self.assertTrue(csv_bytes.startswith(b"\xef\xbb\xbf"))
        self.assertIn("李四", csv_bytes.decode("utf-8"))

        # 8. DELETE /api/catalog
        st, raw, _ = self._req("DELETE", f"/api/catalog?id={item_id}")
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw.decode("utf-8"))["ok"])

        # 9. 畸形 JSON 返回 400
        st, raw, _ = self._req(
            "POST",
            "/api/tools/lookup_catalog",
            data=b"{bad-json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st, 400)
        self.assertFalse(json.loads(raw.decode("utf-8"))["ok"])

        # 10. POST /api/catalog/quick_add 自动入库 + 外观词 lookup_catalog 命中 10元
        fake_resp = {
            "ok": True,
            "model": "MiniCPM-V-4.7-35B-A3B",
            "item": {
                "name": "白色陶瓷马克杯",
                "aliases": "白杯子,陶瓷杯,圆耳马克杯",
                "category": "日用",
                "price": "10元",
                "stock_status": "在售",
                "highlights": "纯白釉面，圆弧手柄，哑光杯身",
            },
            "voice_note": {"price": "10元", "stock_status": ""},
            "error": "",
        }
        with mock.patch.object(ocr_importer, "describe_product_from_image", return_value=fake_resp):
            st, qa_res = self._json_post(
                "/api/catalog/quick_add",
                {"image_base64": b64_png, "note": "这个卖10元", "auto_save": True},
            )
        self.assertEqual(st, 200)
        self.assertTrue(qa_res["ok"])
        self.assertTrue(qa_res["saved"])
        self.assertEqual(qa_res["item"]["price"], "10元")
        qa_id = qa_res["id"]
        rel_img_path = qa_res["item"]["image_path"]
        self.assertEqual(rel_img_path, f"catalog_images/item_{qa_id}.png")
        saved_img_path = self.ctx.resolve_catalog_image_path(rel_img_path)
        self.assertIsNotNone(saved_img_path)
        self.assertTrue(saved_img_path.is_file())
        self.assertIsNone(self.ctx.resolve_catalog_image_path("../../etc/passwd"))
        self.assertEqual(qa_res["item"]["image_url"], f"/api/catalog/image/{qa_id}")

        # 校验图片读取接口与非数字 ID 400
        st, img_bytes, img_hdrs = self._req("GET", f"/api/catalog/image/{qa_id}")
        self.assertEqual(st, 200)
        self.assertEqual(img_bytes, MINIMAL_PNG_BYTES)
        self.assertIn("image/png", img_hdrs.get("Content-Type", ""))

        st, _, _ = self._req("GET", "/api/catalog/image/not-a-number")
        self.assertEqual(st, 400)

        st, lk_visual = self._json_post("/api/tools/lookup_catalog", {"query": "哑光杯身"})
        self.assertEqual(st, 200)
        self.assertEqual(lk_visual["count"], 1)
        self.assertEqual(lk_visual["items"][0]["price"], "10元")

        # 校验 /api/state 透出 last_matched_item 且支持过期
        st, raw_state, _ = self._req("GET", "/api/state")
        self.assertEqual(st, 200)
        st_data = json.loads(raw_state.decode("utf-8"))
        self.assertIsNotNone(st_data["last_matched_item"])
        self.assertEqual(st_data["last_matched_item"]["name"], "白色陶瓷马克杯")
        self.assertEqual(st_data["last_matched_item"]["price"], "10元")
        self.assertIsNone(self.ctx.get_last_matched_item(max_age_sec=0.0))

        # 10b. POST /api/catalog/visual_lookup 模拟顾客换角度拍照问价（命中 + 防胡报价未命中）
        re_angle_resp = {
            "ok": True,
            "model": "MiniCPM-V-4.7-35B-A3B",
            "item": {
                "name": "纯白手冲马克杯",
                "aliases": "白杯子,哑光马克杯",
                "category": "日用",
                "price": "999元",  # 故意模拟模型瞎猜价格，必须以数据库 10元 为准
                "stock_status": "在售",
                "highlights": "白色釉面,圆弧手柄,哑光杯身",
            },
            "voice_note": {"price": "", "stock_status": ""},
            "error": "",
        }
        before_count = len(self.store.list_catalog_items())
        with mock.patch.object(ocr_importer, "describe_product_from_image", return_value=re_angle_resp):
            st, vl_hit = self._json_post(
                "/api/catalog/visual_lookup",
                {"image_base64": b64_png, "note": "这个多少钱"},
            )
        self.assertEqual(st, 200)
        self.assertTrue(vl_hit["ok"])
        self.assertTrue(vl_hit["matched"])
        self.assertEqual(vl_hit["items"][0]["id"], qa_id)
        self.assertEqual(vl_hit["items"][0]["price"], "10元")
        self.assertIn("10元", vl_hit["reply"])
        self.assertNotIn("999元", vl_hit["reply"])
        self.assertEqual(len(self.store.list_catalog_items()), before_count)

        miss_resp = {
            "ok": True,
            "model": "MiniCPM-V-4.7-35B-A3B",
            "item": {
                "name": "白色办公剪刀",
                "aliases": "剪刀,文具剪",
                "category": "文具",
                "price": "待确认",
                "stock_status": "在售",
                "highlights": "白色,塑料材质,简约",
            },
            "voice_note": {"price": "", "stock_status": ""},
            "error": "",
        }
        with mock.patch.object(ocr_importer, "describe_product_from_image", return_value=miss_resp):
            st, vl_miss = self._json_post(
                "/api/catalog/visual_lookup",
                {"image_base64": b64_png},
            )
        self.assertEqual(st, 200)
        self.assertTrue(vl_miss["ok"])
        self.assertFalse(vl_miss["matched"])
        self.assertEqual(vl_miss["count"], 0)
        self.assertIn("老板", vl_miss["reply"])

        # 10c. POST /api/sim/chat 语音口语查库 + 拍照混合 + POST /api/sim/tts 返回 WAV
        fake_chat = {
            "ok": True,
            "model": "MiniCPM5-15B-A2.5B",
            "reply": "这款白色陶瓷马克杯店内标价10元，目前在售。",
            "error": "",
        }
        with mock.patch.object(ocr_importer, "chat_reception_reply", return_value=fake_chat):
            st, sim_res = self._json_post(
                "/api/sim/chat",
                {"message": "请问白色陶瓷马克杯多少钱？"},
            )
        self.assertEqual(st, 200)
        self.assertTrue(sim_res["ok"])
        self.assertTrue(sim_res["matched"])
        self.assertEqual(sim_res["items"][0]["price"], "10元")
        self.assertIn("10元", sim_res["reply"])

        fake_wav = b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80\x3e\x00\x00\x00\x7d\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
        with mock.patch.object(
            ocr_importer,
            "synthesize_speech_wav",
            return_value={"ok": True, "model": "VoxCPM2", "mime": "audio/wav", "audio_bytes": fake_wav, "error": ""},
        ):
            st, wav_out, wav_hdrs = self._req(
                "POST",
                "/api/sim/tts",
                data=json.dumps({"text": "您好"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
        self.assertEqual(st, 200)
        self.assertEqual(wav_out, fake_wav)
        self.assertIn("audio/wav", wav_hdrs.get("Content-Type", ""))

        # 删除商品时安全清理对应图片文件
        st, raw_del, _ = self._req("DELETE", f"/api/catalog?id={qa_id}")
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw_del.decode("utf-8"))["ok"])
        self.assertFalse(saved_img_path.exists())

        with mock.patch.object(ocr_importer, "describe_product_from_image", return_value=fake_resp):
            st, qa_preview = self._json_post(
                "/api/catalog/quick_add",
                {"image_base64": b64_png, "note": "这个卖10元", "auto_save": False},
            )
        self.assertEqual(st, 200)
        self.assertTrue(qa_preview["ok"])
        self.assertFalse(qa_preview["saved"])


class TestGuardLogic(unittest.TestCase):
    """guard_logic.py：阈值、停留、抖动容错、过道远距、冷却期、手动触发。"""

    def test_presence_and_jitter_tolerance(self) -> None:
        clock = FakeClock(0.0)
        cfg = guard_logic.GuardConfig(
            min_box_ratio=0.12,
            hold_seconds=1.5,
            max_missed_frames=2,
            cooldown_seconds=5.0,
        )
        sm = guard_logic.GuardStateMachine(config=cfg, clock=clock)
        sm.mark_ready(0.0)

        # 过道远距（面积占比 0.05 < 0.12）持续很久也不触发
        for t in (0.0, 0.5, 1.0, 2.0, 3.0):
            self.assertIsNone(sm.process_detection([0.05], now=t))
        self.assertEqual(sm.state, guard_logic.GuardState.STANDBY)

        # 近距开始停留
        self.assertIsNone(sm.process_detection([0.15], now=10.0))
        # 单帧、双帧丢检抖动容错：不重置计时
        self.assertIsNone(sm.process_detection([], now=10.4))
        self.assertIsNone(sm.process_detection([0.02], now=10.8))
        # 恢复命中并在 1.5s 后触发
        self.assertIsNone(sm.process_detection([0.18], now=11.2))
        trigger = sm.process_detection([0.20], now=11.6)
        self.assertEqual(trigger, "vision_auto")
        self.assertEqual(sm.state, guard_logic.GuardState.HANDOFF_ACTIVE)

    def test_cooldown_and_manual_trigger(self) -> None:
        clock = FakeClock(0.0)
        sm = guard_logic.GuardStateMachine(
            config=guard_logic.GuardConfig(min_box_ratio=0.12, hold_seconds=1.0, cooldown_seconds=5.0),
            clock=clock,
        )
        sm.mark_ready(0.0)
        sm.complete_standby(now=10.0, enter_cooldown=True)

        # 冷却期内（10~15s）不自动触发
        self.assertIsNone(sm.process_detection([0.25], now=11.0))
        self.assertIsNone(sm.process_detection([0.25], now=13.0))
        self.assertEqual(sm.state, guard_logic.GuardState.STANDBY)

        # 冷却期内手动触屏触发可立即响应
        self.assertTrue(sm.request_manual_trigger("touch_button", now=13.5))
        self.assertEqual(sm.state, guard_logic.GuardState.HANDOFF_ACTIVE)
        self.assertEqual(sm.last_trigger_type, "touch_button")

    def test_require_leave_prevents_repeated_self_wake_while_seated(self) -> None:
        clock = FakeClock(0.0)
        sm = guard_logic.GuardStateMachine(
            config=guard_logic.GuardConfig(
                min_box_ratio=0.12,
                hold_seconds=1.0,
                cooldown_seconds=5.0,
                leave_reset_seconds=2.5,
            ),
            clock=clock,
        )
        sm.mark_ready(0.0)
        sm.complete_standby(now=10.0, enter_cooldown=True, require_leave=True)
        # 冷却结束后，人一直坐在镜头前不动不应反复自动触发
        for t in (16.0, 18.0, 22.0, 30.0):
            self.assertIsNone(sm.process_detection([0.25], now=t))
        self.assertEqual(sm.state, guard_logic.GuardState.STANDBY)
        # 连续离开画面 >= 2.5s 后才解锁
        self.assertIsNone(sm.process_detection([], now=31.0))
        self.assertIsNone(sm.process_detection([], now=32.5))
        self.assertIsNone(sm.process_detection([], now=33.6))
        # 新访客再次走近停留 1.0s 正常触发
        self.assertIsNone(sm.process_detection([0.25], now=34.0))
        self.assertEqual(sm.process_detection([0.25], now=35.1), "vision_auto")


class TestSupervisor(unittest.TestCase):
    """supervisor.py：cam 释放顺序、静音 35s、硬上限 180s、401 快速退回、end_session 3s。"""

    def test_camera_release_order_and_callbacks(self) -> None:
        order: List[str] = []

        class FakeCam:
            def close(self) -> None:
                order.append("cam.close")

        def sleeper(sec: float) -> None:
            order.append(f"sleep:{sec}")

        supervisor_mod.release_camera(FakeCam(), wait_seconds=0.4, sleeper=sleeper)
        self.assertEqual(order, ["cam.close", "sleep:0.4"])

    def _make_sup(
        self,
        log_path: Path,
        clock: FakeClock,
        proc: FakeProcess,
        order: Optional[List[str]] = None,
    ) -> supervisor_mod.O5Supervisor:
        events = order if order is not None else []
        cfg = supervisor_mod.O5SupervisorConfig(
            binary_path="/fake/o5-harness-rs",
            log_path=str(log_path),
            idle_timeout=35.0,
            max_duration=180.0,
            camera_release_wait=0.4,
            cooldown_seconds=5.0,
            poll_interval=0.0,
            default_end_delay=3.0,
        )

        def factory(_cmd: Any) -> FakeProcess:
            events.append("spawn_o5")
            return proc

        return supervisor_mod.O5Supervisor(
            config=cfg,
            subprocess_factory=factory,
            clock=clock,
            wall_clock=clock,
            sleeper=lambda sec: events.append(f"sleep:{sec}"),
            release_camera_cb=lambda: events.append("release_camera"),
            cleanup_stale_cb=lambda _b: (events.append("cleanup_stale") or 0),
        )

    def test_idle_timeout_and_hard_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "o5_harness_rs.log"
            log_path.write_text("boot\n", encoding="utf-8")
            clock = FakeClock(100.0)
            proc = FakeProcess()
            events: List[str] = []
            sup = self._make_sup(log_path, clock, proc, events)

            sup._prepare_hardware_and_launch("vision_auto")
            self.assertLess(events.index("release_camera"), events.index("spawn_o5"))
            self.assertIn("sleep:0.4", events)

            # 静音 34s 不退出，35s 触发 idle_timeout
            clock.advance(34.0)
            self.assertIsNone(sup.evaluate_once())
            clock.advance(1.5)
            self.assertEqual(sup.evaluate_once(), "idle_timeout")

            # 硬上限 180s（持续写入日志刷新活动时间）
            clock2 = FakeClock(200.0)
            proc2 = FakeProcess()
            sup2 = self._make_sup(log_path, clock2, proc2)
            sup2._prepare_hardware_and_launch("vision_auto")
            for step in range(1, 7):
                clock2.advance(30.0)
                log_path.write_text(f"alive {step}\n", encoding="utf-8")
                decision = sup2.evaluate_once()
                if step < 6:
                    self.assertIsNone(decision)
                else:
                    self.assertEqual(decision, "max_duration")

    def test_auth_401_and_end_session_delay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "o5_harness_rs.log"
            log_path.write_text("", encoding="utf-8")

            # 401/403 裸数字不误报，上下文鉴权错误正常命中
            self.assertIsNone(supervisor_mod.detect_auth_error("2026-12-21 14:03:00 INFO ok"))
            self.assertIsNone(supervisor_mod.detect_auth_error("connected port 4012 latency 403ms"))
            self.assertIsNotNone(supervisor_mod.detect_auth_error("HTTP 401 Unauthorized"))
            self.assertIsNotNone(supervisor_mod.detect_auth_error("设备未绑定"))

            # 401 快速退回
            clock = FakeClock(100.0)
            proc = FakeProcess()
            sup = self._make_sup(log_path, clock, proc)
            sup._prepare_hardware_and_launch("touch_button")
            log_path.write_text("HTTP 401 Unauthorized: invalid api key\n", encoding="utf-8")
            self.assertEqual(sup.evaluate_once(), "auth_error")
            self.assertTrue(sup._needs_error_recover)

            # end_session 3s 延时退出
            log_path.write_text("", encoding="utf-8")
            clock2 = FakeClock(300.0)
            proc2 = FakeProcess()
            sup2 = self._make_sup(log_path, clock2, proc2)
            sup2._prepare_hardware_and_launch("vision_auto")
            self.assertTrue(sup2.request_end_session(summary="再见", delay=3.0))
            clock2.advance(2.5)
            self.assertIsNone(sup2.evaluate_once())
            clock2.advance(0.6)
            self.assertEqual(sup2.evaluate_once(), "end_session_tool")

            # terminate 超时时升级 SIGKILL 并 wait
            hanging_proc = FakeProcess(exit_on_terminate=False)
            sup2.config.terminate_timeout = 0.1
            code = sup2._terminate_process(hanging_proc)
            self.assertEqual(code, -9)
            self.assertIn("terminate", hanging_proc.events)
            self.assertIn("kill", hanging_proc.events)
            self.assertIn("wait", hanging_proc.events)

            # 日志单次增量超过 64KB 时仅读尾部并推进偏移量
            big_log = Path(tmp) / "big_o5.log"
            big_log.write_text("", encoding="utf-8")
            clock3 = FakeClock(400.0)
            proc3 = FakeProcess()
            sup3 = self._make_sup(big_log, clock3, proc3)
            sup3._prepare_hardware_and_launch("vision_auto")
            noise = "x" * (100 * 1024) + "\nHTTP 401 Unauthorized\n"
            big_log.write_text(noise, encoding="utf-8")
            self.assertEqual(sup3.evaluate_once(), "auth_error")
            self.assertEqual(sup3._log_offset, big_log.stat().st_size)


class TestBoardAndBusyLock(unittest.TestCase):
    """board_ui 与 main.BusyLock 基础校验。"""

    def test_board_ui_helpers(self) -> None:
        self.assertEqual(board_ui.hit_test(100, 350), "consult")
        self.assertEqual(board_ui.hit_test(500, 375), "shop_mode")
        self.assertEqual(board_ui.hit_test(580, 450), "exit")
        self.assertIsNone(board_ui.hit_test(10, 10))
        badge, notice = board_ui.status_message_for_mode("ERROR_RECOVER")
        self.assertEqual(badge, "服务异常")
        self.assertIn("老板", notice)

        view = board_ui.BoardViewState(
            matched_item_name="白色陶瓷马克杯",
            matched_item_price="10元",
            matched_item_image_path="/tmp/nonexistent.png",
            matched_item_status="在售",
            anim_phase=2,
            presence_progress=0.6,
        )
        self.assertEqual(view.matched_item_name, "白色陶瓷马克杯")
        self.assertEqual(view.matched_item_price, "10元")
        self.assertEqual(view.anim_phase, 2)
        self.assertAlmostEqual(view.presence_progress, 0.6)
        ui = board_ui.BoardUI(data_dir="/tmp")
        self.assertIsNone(ui._load_item_image(view.matched_item_image_path))
        self.assertIsNone(ui._resolve_item_image_path("../../etc/passwd"))

    def test_busy_lock_acquire_and_safe_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "busy"
            lock = main_mod.BusyLock(lock_path)
            ok, _ = lock.acquire()
            self.assertTrue(ok)
            self.assertEqual(lock_path.read_text(encoding="utf-8").strip(), str(os.getpid()))
            self.assertTrue(lock.release())
            self.assertFalse(lock_path.exists())

    def test_model_traces_recording_masking_and_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "trace_test.db"
            st = storage_mod.GreeterStorage(db_path)
            try:
                st.add_catalog_item(
                    name="Aqara 语音伴侣 H1",
                    aliases="H1,语音遥控器",
                    category="数码配件",
                    price="179元",
                    stock_status="在售",
                    highlights="白色方块，语音遥控红外家电",
                )
                st.add_catalog_item(
                    name="全屋高端定制调光方案",
                    aliases="定制方案",
                    category="定制服务",
                    price="待确认",
                    stock_status="待确认",
                    highlights="按户型出图报价",
                )
                st.set_setting("notify_channel", "agenthand")
                st.set_setting("agenthand_webhook_url", "13900009999")

                class _FakeNotifier:
                    def send(self, **_kwargs: Any) -> Tuple[bool, str, str]:
                        return True, "agenthand", "AI 电话外呼已触发（尾号 9999）"

                ctx = web_server.WebAppContext(
                    storage=st,
                    notifier=_FakeNotifier(),
                    data_dir=tmp,
                )
                srv = web_server.create_web_server(ctx, host="127.0.0.1", port=0)
                srv.start_background()
                port = srv.bound_port
                base = f"http://127.0.0.1:{port}"
                def _req_json(url: str, method: str = "GET", payload: Optional[Dict[str, Any]] = None) -> Tuple[int, Dict[str, Any]]:
                    data = json.dumps(payload).encode("utf-8") if payload is not None else None
                    headers = {"Content-Type": "application/json"} if data is not None else {}
                    req = urllib.request.Request(url, data=data, headers=headers, method=method)
                    try:
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            return resp.status, json.loads(resp.read().decode("utf-8"))
                    except urllib.error.HTTPError as exc:
                        return exc.code, json.loads(exc.read().decode("utf-8"))

                try:
                    # 1. 型号硬约束命中
                    code1, res1 = _req_json(f"{base}/api/tools/lookup_catalog", method="POST", payload={"query": "语音伴侣 H1"})
                    self.assertEqual(code1, 200)
                    self.assertEqual(res1["count"], 1)

                    # 2. 宽泛词拦截防盲猜
                    code2, res2 = _req_json(f"{base}/api/tools/lookup_catalog", method="POST", payload={"query": "传感器"})
                    self.assertEqual(code2, 200)
                    self.assertEqual(res2["count"], 0)

                    # 3. 未定价定制项触发转人工兜底
                    code3, res3 = _req_json(f"{base}/api/tools/lookup_catalog", method="POST", payload={"query": "全屋高端定制调光方案"})
                    self.assertEqual(code3, 200)
                    self.assertIn("严禁猜测", res3["note"])

                    # 4. 留资并触发 AgentHand 外呼（需自动脱敏手机号与姓名）
                    code4, res4 = _req_json(
                        f"{base}/api/tools/save_lead",
                        method="POST",
                        payload={
                            "visitor_name": "陈大明",
                            "contact": "13688425678",
                            "intent": "咨询全屋定制方案",
                            "urgency": "high",
                        },
                    )
                    self.assertEqual(code4, 200)
                    self.assertTrue(res4["notified"])

                    # 4b. 大模型常见占位假号必须硬拦截（不落库、不拨号）
                    for fake_num in ("13812345678", "13800138000", "13888888888"):
                        code_fake, res_fake = _req_json(
                            f"{base}/api/tools/save_lead",
                            method="POST",
                            payload={
                                "visitor_name": "张先生",
                                "contact": fake_num,
                                "intent": "购买C200电机",
                            },
                        )
                        self.assertEqual(code_fake, 400)
                        self.assertFalse(res_fake["ok"])
                        self.assertEqual(res_fake["guardrail_flag"], "guard_blocked")
                    self.assertEqual(len(st.list_recent_leads(limit=20)), 1)

                    # 4c. 订购类无联系方式绕过留资直接调用 notify_owner 必须被拦截
                    code_no_contact, res_no_contact = _req_json(
                        f"{base}/api/tools/notify_owner",
                        method="POST",
                        payload={
                            "urgency": "normal",
                            "reason": "顾客购买C200和M200，询问能否明天下午送到北京",
                        },
                    )
                    self.assertEqual(code_no_contact, 200)
                    self.assertFalse(res_no_contact["ok"])
                    self.assertEqual(res_no_contact["guardrail_flag"], "guard_blocked")

                    # 5. 查询实时追踪接口与脱敏断言
                    code5, tr_res = _req_json(f"{base}/api/traces?limit=20")
                    self.assertEqual(code5, 200)
                    self.assertGreaterEqual(tr_res["count"], 4)
                    flags = {t["guardrail_flag"] for t in tr_res["traces"]}
                    self.assertIn("exact_model_match", flags)
                    self.assertIn("vague_clarify", flags)
                    self.assertIn("fallback_unpriced", flags)
                    self.assertIn("lead_notified", flags)
                    self.assertGreaterEqual(tr_res["summary"]["minicpm_decisions"], 4)
                    self.assertGreaterEqual(tr_res["summary"]["fallback_guards"], 2)

                    # 6. 验证历史 <token:***7845> 二次清洗及 JSON / Markdown 导出边界自洽
                    st.add_model_trace(
                        stage="o5_tool",
                        model_name="MiniCPM-o-5.0",
                        deployment="松果 CAM o5-harness-rs -> 云端全双工",
                        tool_name="save_lead",
                        input_summary="测试旧格式清洗",
                        decision_summary="已通过 AgentHand 发起外呼 (<token:***7845>)",
                        guardrail_flag="ok",
                        detail={"notify_detail": "已通过 AgentHand 发起外呼 (<token:***7845>)"},
                    )
                    with urllib.request.urlopen(f"{base}/api/traces/export.json", timeout=5) as resp:
                        raw_json = resp.read().decode("utf-8")
                    self.assertNotIn("13688425678", raw_json)
                    self.assertNotIn("陈大明", raw_json)
                    self.assertNotIn("<token:", raw_json)
                    self.assertNotIn("7845", raw_json)
                    self.assertIn("<redacted>", raw_json)
                    self.assertIn("136****5678", raw_json)
                    self.assertIn("MiniCPM-o-5.0", raw_json)
                    self.assertIn("YOLO11n", raw_json)
                    self.assertIn("VoxCPM2", raw_json)
                    parsed_export = json.loads(raw_json)
                    self.assertIn("covered_models", parsed_export)
                    self.assertIn("covered_tools", parsed_export)

                    with urllib.request.urlopen(f"{base}/api/traces/export.md", timeout=5) as resp:
                        raw_md = resp.read().decode("utf-8")
                    self.assertNotIn("13688425678", raw_md)
                    self.assertNotIn("陈大明", raw_md)
                    self.assertNotIn("<token:", raw_md)
                    self.assertIn("本次导出实际覆盖模型", raw_md)
                    self.assertIn("模型职责与部署边界", raw_md)
                    self.assertIn("fallback_unpriced", raw_md)
                    self.assertIn("AgentHand call_dial", raw_md)
                finally:
                    srv.shutdown()
            finally:
                st.close()


class TestStaticRedLines(unittest.TestCase):
    """静态规范红线检查：无 Emoji、零第三方强依赖、deploy.sh 语法与无硬编码密钥。"""

    EMOJI_RE = re.compile(
        "["
        "\U0001F300-\U0001FAFF"
        "\U00002600-\U000027BF"
        "\U0001F1E6-\U0001F1FF"
        "\U00002300-\U000023FF"
        "]"
    )
    FORBIDDEN_IMPORTS = {"fastapi", "uvicorn", "flask", "requests", "numpy", "cv2"}

    def test_no_emoji_in_py_and_html(self) -> None:
        hits: List[str] = []
        for path in sorted(PROJECT_ROOT.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            for idx, line in enumerate(text.splitlines(), start=1):
                if self.EMOJI_RE.search(line):
                    hits.append(f"{path.relative_to(PROJECT_ROOT)}:{idx}")
        self.assertFalse(self.EMOJI_RE.search(web_server.ADMIN_HTML), "ADMIN_HTML 包含 Emoji")
        self.assertIn("liveMatchBox", web_server.ADMIN_HTML)
        self.assertIn("稍等，我看到了，我帮您查一下。", web_server.ADMIN_HTML)
        self.assertIn("simSpeakSeq", web_server.ADMIN_HTML)
        self.assertIsNone(re.search(r'(?:src|href)=["\']https?://', web_server.ADMIN_HTML), "ADMIN_HTML 不应引用外部 CDN")
        self.assertEqual(hits, [], f"发现 Emoji 字符: {hits}")

    def test_zero_forbidden_third_party_imports(self) -> None:
        bad: List[str] = []
        for path in sorted(PROJECT_ROOT.rglob("*.py")):
            if path.parts[-2:] == ("tests", "test_greeter.py"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        root = alias.name.split(".")[0]
                        if root in self.FORBIDDEN_IMPORTS:
                            bad.append(f"{path.relative_to(PROJECT_ROOT)}:{node.lineno} import {root}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    root = node.module.split(".")[0]
                    if root in self.FORBIDDEN_IMPORTS:
                        bad.append(f"{path.relative_to(PROJECT_ROOT)}:{node.lineno} from {root}")
        self.assertEqual(bad, [], f"发现禁用的第三方依赖: {bad}")

    def test_deploy_sh_syntax_and_no_secrets(self) -> None:
        deploy_path = PROJECT_ROOT / "deploy.sh"
        self.assertTrue(deploy_path.is_file())
        proc = subprocess.run(
            ["bash", "-n", str(deploy_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"deploy.sh 语法错误: {proc.stderr}")

        content = deploy_path.read_text(encoding="utf-8")
        # 禁止出现 sshpass 或常见硬编码密码/Key 赋值
        self.assertNotIn("sshpass", content)
        self.assertIsNone(
            re.search(r'(?i)(password|passwd|api_key|secret)\s*=\s*["\'][^"\']{4,}["\']', content),
            "deploy.sh 疑似包含硬编码密码或 API Key",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
