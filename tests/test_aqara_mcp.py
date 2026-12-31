"""Aqara MCP 门店开店/闭店场景联动单元测试（纯本地模拟 HTTP，零真实网络与凭证）。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from greeter import aqara_mcp, o5_config_gen, storage


class TestAqaraMcp(unittest.TestCase):
    def test_parse_scenes_supports_outputs_table_and_json_list(self) -> None:
        table_payload = {
            "outputs": [
                ["scene name", "scene id"],
                ["门店开店营业", "scn_open_001"],
                ["门店闭店安防", "scn_close_002"],
            ]
        }
        scenes = aqara_mcp.parse_scenes(table_payload)
        self.assertEqual(
            scenes,
            [
                {"id": "scn_open_001", "name": "门店开店营业"},
                {"id": "scn_close_002", "name": "门店闭店安防"},
            ],
        )

        json_list = {"scenes": [{"sceneId": "s1", "sceneName": "开灯"}]}
        self.assertEqual(aqara_mcp.parse_scenes(json_list), [{"id": "s1", "name": "开灯"}])

        homes_table = {"outputs": [["home name", "home id"], ["门店A", "h1"], ["住宅B", "h2"]]}
        self.assertEqual(
            aqara_mcp.parse_homes(homes_table),
            [{"id": "h1", "name": "门店A"}, {"id": "h2", "name": "住宅B"}],
        )

    def test_open_and_close_shop_scene_execution_and_secret_redaction(self) -> None:
        aqara_mcp.reset_scene_cooldown()
        calls: list[dict[str, Any]] = []
        secret = "aqara-super-secret-token-xyz"

        def fake_post(url: str, body: bytes, headers: dict[str, str], _timeout: float) -> tuple[int, str]:
            self.assertEqual(headers.get("Authorization"), f"Bearer {secret}")
            req = json.loads(body.decode("utf-8"))
            calls.append(req)
            resp = {"jsonrpc": "2.0", "id": req["id"], "result": {"content": [{"type": "text", "text": '{"code":0}'}]}}
            return 200, "data: " + json.dumps(resp, ensure_ascii=False)

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "aqara_mcp.json"
            aqara_mcp.save_aqara_config(
                {
                    "enabled": True,
                    "allow_voice_control": False,
                    "mcp_url": "https://example.aqara.invalid/mcp",
                    "token": secret,
                    "open_scene_id": "scn_open_1",
                    "open_scene_name": "门店开店灯光",
                    "close_scene_id": "scn_close_2",
                    "close_scene_name": "闭店关灯与安防",
                },
                config_path=cfg_path,
            )
            status = aqara_mcp.get_public_aqara_status(cfg_path)
            self.assertTrue(status["has_token"])
            self.assertFalse(status["allow_voice_control"])
            self.assertNotIn(secret, json.dumps(status))

            with storage.GreeterStorage(":memory:") as st:
                st.add_catalog_item("网关 M200", price="499元/个")
                # 默认关闭语音直控时，语音调用必须拦截
                res_denied = aqara_mcp.run_shop_scene(st, "open_shop", config_path=cfg_path, http_post=fake_post, source="voice")
                self.assertFalse(res_denied["ok"])
                self.assertEqual(res_denied["scene_status"], "confirmation_required")
                self.assertEqual(len(calls), 0)

                aqara_mcp.save_aqara_config({"allow_voice_control": True}, config_path=cfg_path)
                res_open = aqara_mcp.run_shop_scene(st, "open_shop", config_path=cfg_path, http_post=fake_post, source="voice")
                self.assertTrue(res_open["ok"])
                self.assertEqual(res_open["scene_status"], "executed")
                self.assertEqual(res_open["shop_status"], "营业中")
                self.assertEqual(st.get_setting("shop_status"), "营业中")
                self.assertIn("门店开店灯光", res_open["say"])

                # 冷却期内重复触发必须被拦截
                res_dup = aqara_mcp.run_shop_scene(st, "open_shop", config_path=cfg_path, http_post=fake_post, source="voice")
                self.assertFalse(res_dup["ok"])
                self.assertEqual(res_dup["scene_status"], "cooldown")
                self.assertEqual(len(calls), 1)

                res_close = aqara_mcp.run_shop_scene(st, "close_shop", config_path=cfg_path, http_post=fake_post, source="voice")
                self.assertTrue(res_close["ok"])
                self.assertEqual(res_close["scene_status"], "executed")
                self.assertEqual(res_close["shop_status"], "已打烊")
                self.assertEqual(st.get_setting("shop_status"), "已打烊")
                self.assertIn("闭店关灯与安防", res_close["say"])
                # 语音端不得虚构“正在开启摄像头安防”，且不返回 pending_leads 明细
                self.assertNotIn("正在关闭全屋灯光并开启摄像头安防", res_close["say"])
                self.assertNotIn("pending_leads", res_close["daily_review"])

                # 非白名单动作必须拒绝
                res_bad = aqara_mcp.run_shop_scene(st, "unlock_door", config_path=cfg_path, http_post=fake_post)
                self.assertFalse(res_bad["ok"])
                self.assertEqual(res_bad["scene_status"], "rejected")
                self.assertEqual(len(calls), 2)

    def test_scene_receipt_rejects_empty_offline_and_success_false(self) -> None:
        aqara_mcp.reset_scene_cooldown()
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "aqara_mcp.json"
            aqara_mcp.save_aqara_config(
                {
                    "enabled": True,
                    "allow_voice_control": True,
                    "mcp_url": "https://example.aqara.invalid/mcp",
                    "token": "tok_test_receipt",
                    "close_scene_id": "scn_close_2",
                },
                config_path=cfg_path,
            )
            bad_payloads = [
                {"content": []},
                {"content": [{"type": "text", "text": "device offline"}]},
                {"content": [{"type": "text", "text": '{"success": false}'}]},
                {"content": [{"type": "text", "text": '{"status": "failed"}'}]},
            ]
            with storage.GreeterStorage(":memory:") as st:
                for body in bad_payloads:
                    aqara_mcp.reset_scene_cooldown()

                    def fake_bad(_u: str, _b: bytes, _h: dict[str, str], _t: float, b=body) -> tuple[int, str]:
                        return 200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": b})

                    res = aqara_mcp.run_shop_scene(st, "close_shop", config_path=cfg_path, http_post=fake_bad)
                    self.assertFalse(res["ok"], f"不应判为成功: {body}")
                    self.assertEqual(res["scene_status"], "error")

    def test_unconfigured_and_error_never_claim_lights_changed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "aqara_mcp.json"
            with storage.GreeterStorage(":memory:") as st:
                res = aqara_mcp.run_shop_scene(st, "close_shop", config_path=cfg_path)
                self.assertFalse(res["ok"])
                self.assertEqual(res["scene_status"], "unconfigured")
                self.assertEqual(st.get_setting("shop_status"), "已打烊")
                self.assertIn("未能联动", res["say"])

                aqara_mcp.save_aqara_config(
                    {
                        "enabled": True,
                        "mcp_url": "https://example.aqara.invalid/mcp",
                        "token": "tok_secret_123",
                        "close_scene_id": "scn_close_2",
                    },
                    config_path=cfg_path,
                )

                def fail_post(_u: str, _b: bytes, _h: dict[str, str], _t: float) -> tuple[int, str]:
                    return 200, json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "result": {"content": [{"type": "text", "text": "ERROR.MultiHomesNeedChoice"}]},
                        }
                    )

                res_err = aqara_mcp.run_shop_scene(st, "close_shop", config_path=cfg_path, http_post=fail_post)
                self.assertFalse(res_err["ok"])
                self.assertEqual(res_err["scene_status"], "error")
                self.assertIn("触发失败", res_err["say"])
                self.assertNotIn("tok_secret_123", json.dumps(res_err))

    def test_home_id_is_not_the_scene_id(self):
        table = {"outputs": [["homeId", "sceneName", "sceneId"],
                             ["house", "开门", "morning"], ["house", "闭店", "night"]]}
        self.assertEqual([s["id"] for s in aqara_mcp.parse_scenes(table)], ["morning", "night"])

    def test_scene_preview_no_write_and_single_inflight_operation(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        aqara_mcp.reset_scene_cooldown()
        self.addCleanup(aqara_mcp.reset_scene_cooldown)
        received, go = threading.Event(), threading.Event()
        calls = []
        def send(url, body, headers, timeout):
            calls.append(json.loads(body)["params"]["arguments"])
            received.set()
            go.wait(3)
            return 200, json.dumps({"id": 1, "result": {"structuredContent": {"ok": True}}})
        with tempfile.TemporaryDirectory() as tmp, storage.GreeterStorage(":memory:") as st:
            config = Path(tmp) / "config.json"
            st.set_setting("shop_status", "营业中")
            def check(action="close_shop", confirmed=""):
                return aqara_mcp.run_shop_scene(st, action, config, send, source="test",
                                                confirmed_scene_id=confirmed)
            self.assertEqual(check()["scene_status"], "unconfigured")
            aqara_mcp.save_aqara_config({"enabled": True, "token": "mock", "mcp_url": "https://test.invalid",
                                         "open_scene_id": "day", "close_scene_id": "night"}, config)
            self.assertEqual(check()["scene_status"], "preview")
            self.assertEqual(check(confirmed="stale")["scene_status"], "preview")
            self.assertEqual(calls, [])
            self.assertEqual(st.get_setting("shop_status"), "营业中")
            with ThreadPoolExecutor(max_workers=1) as pool:
                task = pool.submit(check, "close_shop", "night")
                try:
                    self.assertTrue(received.wait(2))
                    self.assertEqual(check(confirmed="night")["scene_status"], "busy")
                    self.assertEqual(check("open_shop", "day")["scene_status"], "busy")
                    self.assertEqual(st.get_setting("shop_status"), "营业中")
                finally:
                    go.set()
                self.assertEqual(task.result()["scene_status"], "executed")
            self.assertEqual(calls, [{"sceneId": "night"}])
            self.assertEqual(st.get_setting("status_label"), "已打烊")
            self.assertEqual(st.get_setting("shop_status"), "已打烊")

    def test_ambiguous_or_failed_receipt_preserves_business_state(self):
        from unittest.mock import patch
        aqara_mcp.reset_scene_cooldown()
        self.addCleanup(aqara_mcp.reset_scene_cooldown)
        with tempfile.TemporaryDirectory() as tmp, storage.GreeterStorage(":memory:") as st:
            config = Path(tmp) / "config.json"
            st.set_setting("shop_status", "营业中")
            aqara_mcp.save_aqara_config({"enabled": True, "token": "mock", "mcp_url": "https://test.invalid",
                                         "close_scene_id": "night"}, config)
            def trigger(payload):
                def send(*args):
                    return 200, json.dumps({"id": 1, "result": {"structuredContent": payload}})
                return aqara_mcp.run_shop_scene(st, "close_shop", config, send)
            for data in ({"code":0, "status":"pending"}, {"success":False}, {"ok":False}, {}):
                self.assertFalse(trigger(data)["ok"])
                self.assertEqual(st.get_setting("shop_status"), "营业中")
            with patch.object(st, "update_settings", side_effect=OSError("mock storage error")):
                res = trigger({"code":0})
                self.assertEqual(res["scene_status"], "executed_status_unsaved")
                self.assertFalse(res["ok"])
                self.assertEqual(st.get_setting("shop_status"), "营业中")

    def test_close_voice_avoids_raw_query_and_free_text(self):
        aqara_mcp.reset_scene_cooldown()
        with tempfile.TemporaryDirectory() as tmp, storage.GreeterStorage(":memory:") as st:
            config = Path(tmp) / "config.json"
            aqara_mcp.save_aqara_config({"allow_voice_control": True, "voice_passphrase": "演练"}, config)
            st.add_lead(intent="虚拟顾客甲到店预约")
            st.record_product_metric("missing", "模拟访客乙的临时请求")
            result = aqara_mcp.run_shop_scene(st, "close_shop", config, source="voice", passphrase="演练")
            self.assertEqual(result["daily_review"]["leads_today"], 1)
            self.assertNotIn("模拟访客乙", str(result))
            self.assertNotIn("虚拟顾客甲", str(aqara_mcp.build_daily_review(st)))

    def test_review_storage_failure_never_announces_zero(self):
        from unittest.mock import patch
        with storage.GreeterStorage(":memory:") as st, patch.object(st, "get_period_stats", side_effect=OSError):
            rev = aqara_mcp.build_daily_review(st)
            self.assertFalse(rev["available"])
            self.assertIn("暂不可用", rev["speech"])
            self.assertNotIn("0 条", rev["report_text"])

    def test_o5_config_includes_run_shop_scene(self) -> None:
        cfg = o5_config_gen.build_o5_config(settings={"shop_name": "Aqara 测试店"})
        tools = {t["name"]: t for t in cfg["tools"]["custom"]["http"]}
        self.assertIn("run_shop_scene", tools)
        self.assertEqual(
            tools["run_shop_scene"]["parameters"]["properties"]["action"]["enum"],
            ["open_shop", "close_shop"],
        )
        self.assertIn("早上好松果", cfg["foreground"]["taskPrompt"])
        self.assertIn("开始营业", cfg["foreground"]["taskPrompt"])
        self.assertIn("松果，下班了", cfg["foreground"]["taskPrompt"])
        self.assertIn("打印机", cfg["foreground"]["taskPrompt"])

    def test_resolve_compact_voice_shrinks_large_builtin_wav(self) -> None:
        import struct
        import wave

        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets"
            cache = Path(tmp) / "cache"
            assets.mkdir()
            src = assets / "zh-female-bright.wav"
            # 模拟 24kHz 6秒大参考音色 (~288KB)
            n = 24000 * 6
            pcm = struct.pack(f"<{n}h", *[1200 if (i % 40) < 20 else -1200 for i in range(n)])
            with wave.open(str(src), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(24000)
                wf.writeframes(pcm)
            self.assertGreater(src.stat().st_size, 250000)
            resolved = o5_config_gen.resolve_compact_voice(
                "builtin:zh-female-bright",
                assets_dir=assets,
                cache_dir=cache,
            )
            self.assertTrue(resolved.endswith("voice_compact_zh-female-bright.wav"))
            self.assertLessEqual(Path(resolved).stat().st_size, 80000)
            # 缺失资源目录时优雅回退原值
            self.assertEqual(
                o5_config_gen.resolve_compact_voice("builtin:zh-female-bright", assets_dir=Path(tmp) / "missing"),
                "builtin:zh-female-bright",
            )

        pass_cfg = o5_config_gen.build_passphrase_o5_config("close_shop", settings={"shop_name": "Aqara 测试店"})
        pass_tools = {t["name"] for t in pass_cfg["tools"]["custom"]["http"]}
        self.assertEqual(pass_tools, {"run_shop_scene", "end_session"})
        self.assertIn("店长触屏口令核验模式", pass_cfg["foreground"]["taskPrompt"])
        self.assertIn("close_shop", pass_cfg["foreground"]["taskPrompt"])

    def test_daily_review_aggregates_pending_leads_hot_and_missing(self) -> None:
        from datetime import datetime

        today = datetime.now().strftime("%Y-%m-%d")
        with storage.GreeterStorage(":memory:") as st:
            # 先插入 5 条未通知，再插入 101 条已通知（验证无 100 条截断）
            for idx in range(5):
                st.add_lead(
                    visitor_name="张三丰",
                    contact="13812345678",
                    intent=f"预约周六上门勘测 幸福小区3栋{idx}",
                    notified=False,
                )
            for _ in range(101):
                st.add_lead(visitor_name="李四", contact="13900001111", intent="已通知的采购单", notified=True)
            for q in ("网关 M200", "网关 M200", "门窗传感器 T1"):
                st.add_model_trace(
                    stage="o5_tool_call",
                    model_name="MiniCPM-o-5.0",
                    deployment="test",
                    tool_name="lookup_catalog",
                    input_summary=f"query={q}",
                    decision_summary="ok",
                    guardrail_flag="exact_model_match",
                    detail={"query": q},
                )
            st.add_model_trace(
                stage="o5_tool_call",
                model_name="MiniCPM-o-5.0",
                deployment="test",
                tool_name="lookup_catalog",
                input_summary="query=D6V 手机壳",
                decision_summary="not found",
                guardrail_flag="fallback_not_found",
                detail={"query": "D6V 手机壳"},
            )
            rev = aqara_mcp.build_daily_review(st, date_prefix=today)
            self.assertEqual(rev["leads_today"], 106)
            self.assertEqual(rev["notified_today"], 101)
            self.assertEqual(rev["pending_leads_count"], 5)
            self.assertEqual(rev["hot_queries"][0], {"name": "网关 M200", "count": 2})
            self.assertEqual(rev["missing_queries"][0], {"query": "D6V 手机壳", "count": 1})
            # 严禁泄露完整姓名、手机号或住址
            text = json.dumps(rev, ensure_ascii=False)
            self.assertNotIn("张三丰", text)
            self.assertNotIn("13812345678", text)
            self.assertNotIn("幸福小区", text)
            self.assertIn("138****5678", text)
            self.assertIn("D6V 手机壳", rev["speech"])
            self.assertIn("5 条尚未通知跟进", rev["speech"])

    def test_voice_passphrase_protection_and_redaction(self) -> None:
        aqara_mcp.reset_scene_cooldown()
        calls = 0

        def fake_post(_u: str, body: bytes, _h: dict[str, str], _t: float) -> tuple[int, str]:
            nonlocal calls
            calls += 1
            req = json.loads(body.decode("utf-8"))
            return 200, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"content": [{"type": "text", "text": '{"ok": true}'}]}})

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "aqara_mcp.json"
            aqara_mcp.save_aqara_config(
                {
                    "enabled": True,
                    "allow_voice_control": True,
                    "voice_passphrase": "火星一号",
                    "mcp_url": "https://example.aqara.invalid/mcp",
                    "token": "tok_phrase_test",
                    "open_scene_id": "scn_open_1",
                },
                config_path=cfg_path,
            )
            pub = aqara_mcp.get_public_aqara_status(cfg_path)
            self.assertTrue(pub["has_voice_passphrase"])
            self.assertNotIn("火星一号", json.dumps(pub, ensure_ascii=False))

            with storage.GreeterStorage(":memory:") as st:
                r_missing = aqara_mcp.run_shop_scene(st, "open_shop", config_path=cfg_path, http_post=fake_post, source="voice")
                self.assertFalse(r_missing["ok"])
                self.assertEqual(r_missing["scene_status"], "passphrase_required")
                self.assertEqual(calls, 0)

                r_wrong = aqara_mcp.run_shop_scene(
                    st, "open_shop", config_path=cfg_path, http_post=fake_post, source="voice", passphrase="地球二号"
                )
                self.assertFalse(r_wrong["ok"])
                self.assertEqual(r_wrong["scene_status"], "passphrase_invalid")
                self.assertEqual(calls, 0)

                # 允许带标点/空格的语音识别结果通过归一化核验
                r_ok = aqara_mcp.run_shop_scene(
                    st, "open_shop", config_path=cfg_path, http_post=fake_post, source="voice", passphrase="火星 一号！"
                )
                self.assertTrue(r_ok["ok"])
                self.assertEqual(r_ok["scene_status"], "executed")
                self.assertEqual(calls, 1)

                # 触屏营业/打烊按钮：即使关闭语音直控，只要口令正确也放行；错口令与未设口令拒绝
                aqara_mcp.reset_scene_cooldown()
                aqara_mcp.save_aqara_config({"allow_voice_control": False}, config_path=cfg_path)
                r_touch_bad = aqara_mcp.run_shop_scene(
                    st, "open_shop", config_path=cfg_path, http_post=fake_post, source="touch_passphrase", passphrase="错口令"
                )
                self.assertFalse(r_touch_bad["ok"])
                self.assertEqual(r_touch_bad["scene_status"], "passphrase_invalid")
                r_touch_ok = aqara_mcp.run_shop_scene(
                    st, "open_shop", config_path=cfg_path, http_post=fake_post, source="touch_passphrase", passphrase="火星一号"
                )
                self.assertTrue(r_touch_ok["ok"])
                self.assertEqual(r_touch_ok["scene_status"], "executed")

                # 中文数字/阿拉伯数字及“口令是”前缀应归一化一致
                aqara_mcp.reset_scene_cooldown()
                aqara_mcp.save_aqara_config({"voice_passphrase": "6688"}, config_path=cfg_path)
                r_cn_digit = aqara_mcp.run_shop_scene(
                    st, "open_shop", config_path=cfg_path, http_post=fake_post, source="touch_passphrase", passphrase="口令是六六八八！"
                )
                self.assertTrue(r_cn_digit["ok"])
                self.assertEqual(r_cn_digit["scene_status"], "executed")

    def test_conversion_counts_distinct_linked_sessions_in_window(self):
        with storage.GreeterStorage(":memory:") as st:
            day = "2026-12-29"
            first = st.create_session(started_at=day + "T09:00:00")["id"]
            for _ in range(2):
                st.add_lead(session_id=first, created_at=day + "T09:03:00")
            self.assertEqual(aqara_mcp.build_daily_review(st, day)["conversion_rate"], 100.0)
            st.create_session(started_at=day + "T10:00:00")
            earlier = st.create_session(started_at="2026-12-28T23:59:00")["id"]
            st.add_lead(session_id=earlier, created_at=day + "T00:01:00")
            st.add_lead(created_at=day + "T12:00:00")
            daily = aqara_mcp.build_daily_review(st, day)
            self.assertEqual(daily["leads_count"], 4)
            self.assertEqual(daily["converted_sessions"], 1)
            self.assertEqual(daily["conversion_rate"], 50.0)
            self.assertEqual(daily["unattributed_leads"], 2)
            self.assertIn("50.0%", daily["report_text"])
            for period in ("week", "month"):
                review = aqara_mcp.build_period_review(st, period, day)
                self.assertEqual(review["converted_sessions"], 2)
                self.assertEqual(review["conversion_rate"], 66.7)

    def test_unlinked_leads_do_not_manufacture_conversions(self):
        with storage.GreeterStorage(":memory:") as st:
            st.add_lead()
            empty = aqara_mcp.build_daily_review(st)
            self.assertEqual(empty["leads_count"], 1)
            self.assertIsNone(empty["conversion_rate"])
            self.assertNotIn("None%", empty["report_text"])
            st.create_session()
            self.assertEqual(aqara_mcp.build_daily_review(st)["conversion_rate"], 0.0)

    def test_period_review_day_week_month_persists_beyond_trace_limit(self) -> None:
        with storage.GreeterStorage(":memory:") as st:
            # 模拟跨日、跨周、跨月留资与持久化兴趣商品/缺口词
            with st._lock:
                st._conn.execute(
                    "INSERT INTO visitor_sessions (started_at, trigger_type, duration_sec) VALUES (?, ?, ?)",
                    ("2026-12-29T10:00:00", "vision_auto", 60.0),
                )
                st._conn.execute(
                    "INSERT INTO visitor_sessions (started_at, trigger_type, duration_sec) VALUES (?, ?, ?)",
                    ("2026-12-25T11:00:00", "vision_auto", 40.0),
                )
                st._conn.execute(
                    "INSERT INTO visitor_sessions (started_at, trigger_type, duration_sec) VALUES (?, ?, ?)",
                    ("2026-12-05T09:00:00", "touch_button", 50.0),
                )
                st._conn.execute(
                    "INSERT INTO leads (created_at, visitor_name, contact, intent, notified) VALUES (?, ?, ?, ?, ?)",
                    ("2026-12-29T10:05:00", "王五", "13800001111", "网关M200", 0),
                )
                st._conn.execute(
                    "INSERT INTO leads (created_at, visitor_name, contact, intent, notified) VALUES (?, ?, ?, ?, ?)",
                    ("2026-12-25T11:10:00", "赵六", "13900002222", "窗帘电机", 1),
                )
                st._conn.execute(
                    "INSERT INTO leads (created_at, visitor_name, contact, intent, notified) VALUES (?, ?, ?, ?, ?)",
                    ("2026-12-05T09:10:00", "孙七", "13700003333", "智能门锁", 1),
                )
                # 三条留资分别由三次接待产生，无会话关联的历史记录另测。
                st._conn.execute("UPDATE leads SET session_id=id")
                st._conn.commit()
            st.record_product_metric("hot", "网关M200", date_str="2026-12-29", increment=3)
            st.record_product_metric("hot", "网关M200", date_str="2026-12-25", increment=4)
            st.record_product_metric("hot", "智能门锁D200", date_str="2026-12-05", increment=10)
            st.record_product_metric("missing", "全屋定制调光", date_str="2026-12-25", increment=2)

            day_rev = aqara_mcp.build_period_review(st, period="day", anchor_date="2026-12-29")
            self.assertEqual(day_rev["sessions_count"], 1)
            self.assertEqual(day_rev["leads_count"], 1)
            self.assertEqual(day_rev["pending_leads_count"], 1)
            self.assertEqual(day_rev["hot_queries"][0], {"name": "网关M200", "count": 3})

            week_rev = aqara_mcp.build_period_review(st, period="week", anchor_date="2026-12-29")
            self.assertEqual(week_rev["start_date"], "2026-12-23")
            self.assertEqual(week_rev["sessions_count"], 2)
            self.assertEqual(week_rev["leads_count"], 2)
            self.assertEqual(week_rev["hot_queries"][0], {"name": "网关M200", "count": 7})
            self.assertEqual(week_rev["missing_queries"][0], {"query": "全屋定制调光", "count": 2})

            month_rev = aqara_mcp.build_period_review(st, period="month", anchor_date="2026-12-29")
            self.assertEqual(month_rev["start_date"], "2026-12-01")
            self.assertEqual(month_rev["sessions_count"], 3)
            self.assertEqual(month_rev["leads_count"], 3)
            self.assertEqual(month_rev["conversion_rate"], 100.0)
            self.assertEqual(month_rev["hot_queries"][0], {"name": "智能门锁D200", "count": 10})
            self.assertIn("销售与备货建议", month_rev["report_text"])

    def test_parse_lights_filters_out_locks_security_and_sensors(self) -> None:
        payload = {
            "outputs": [
                ["endpoint id", "endpoint name", "device name", "device type", "position name"],
                ["lumi.light.1", "主吊灯", "吸顶灯", "Light", "客厅"],
                ["lumi.light.2", "射灯带", "轨道灯", "LightStrip", "客厅"],
                ["lumi.lock.1", "入户门锁", "智能门锁", "DoorLock", "玄关"],
                ["lumi.cam.1", "安防摄像头", "摄像头G3", "Camera", "客厅"],
                ["lumi.sensor.1", "门窗传感器", "门窗传感器T1", "Sensor", "客厅"],
                ["lumi.sw.1", "餐桌灯开关", "墙壁开关H1", "WallSwitch", "餐厅"],
            ]
        }
        lights = aqara_mcp.parse_lights(payload)
        ids = [x["id"] for x in lights]
        self.assertEqual(ids, ["lumi.light.1", "lumi.light.2", "lumi.sw.1"])
        self.assertEqual(lights[0]["room"], "客厅")

    def test_demo_lighting_scenes_and_room_lights_full_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "aqara_mcp.json"
            aqara_mcp.save_aqara_config(
                {
                    "mcp_url": "https://mcp.example.com/aqara",
                    "token": "demo-secret-tok",
                    "scene_tool_name": "scene_run",
                    "scene_id_param": "scene_ids",
                    "demo_lighting_enabled": True,
                    "demo_scenes": [
                        {"id": "sc_warm", "name": "暖光模式"},
                        {"id": "sc_movie", "name": "观影模式"},
                        {"id": "sc_bright", "name": "明亮模式"},
                    ],
                    "demo_lights": [
                        {"id": "lt_main", "name": "客厅主灯", "room": "客厅", "device_type": "Light"},
                        {"id": "lt_strip", "name": "客厅灯带", "room": "客厅", "device_type": "LightStrip"},
                        {"id": "lt_spot", "name": "展柜射灯", "room": "展区", "device_type": "Light"},
                        # 即使恶意传入门锁也必须被白名单消毒剔除
                        {"id": "lk_front", "name": "入户门锁", "room": "玄关", "device_type": "DoorLock"},
                    ],
                },
                config_path=cfg_path,
            )
            pub = aqara_mcp.get_public_aqara_status(cfg_path)
            self.assertEqual(len(pub["demo_lights"]), 3)
            self.assertNotIn("demo-secret-tok", json.dumps(pub, ensure_ascii=False))

            # 1. 查询可演示清单
            r_list = aqara_mcp.control_demo_lighting("list", config_path=cfg_path)
            self.assertTrue(r_list["ok"])
            self.assertEqual(r_list["demo_status"], "ready")
            self.assertIn("暖光模式", r_list["say"])
            self.assertIn("客厅主灯", r_list["say"])

            calls: list[tuple[str, dict]] = []

            def fake_post(url, body, headers, timeout):
                req = json.loads(body.decode("utf-8"))
                p = req.get("params") or {}
                tname = p.get("name", "")
                args = p.get("arguments") or {}
                calls.append((tname, args))
                if tname == "device_status_inquiry":
                    did = (args.get("device_ids") or [""])[0]
                    return 200, json.dumps({
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "structuredContent": {
                                "outputs": [
                                    ["endpoint id", "status"],
                                    [did, {"online_offline": "online", "on_off": "on", "brightness": 80, "color_temperature": 3000}],
                                ]
                            }
                        },
                    })
                return 200, json.dumps({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"structuredContent": {"result": {"code": 0, "message": "success"}}},
                })

            # 2. 切换白名单灯光场景（支持去尾缀匹配「暖光」）
            r_scene = aqara_mcp.control_demo_lighting(
                "scene", "暖光", config_path=cfg_path, http_post=fake_post, cooldown_seconds=0.0
            )
            self.assertTrue(r_scene["ok"])
            self.assertEqual(r_scene["demo_status"], "executed")
            self.assertEqual(calls[-1], ("scene_run", {"scene_ids": ["sc_warm"]}))

            # 3. 未授权场景严格拦截
            r_unauth = aqara_mcp.control_demo_lighting(
                "scene", "关闭全屋安防", config_path=cfg_path, http_post=fake_post
            )
            self.assertFalse(r_unauth["ok"])
            self.assertEqual(r_unauth["demo_status"], "not_authorized")

            # 4. 单灯开灯 + 亮度 + 色温组合控制与快速回读
            calls.clear()
            r_one = aqara_mcp.control_demo_lighting(
                "light_on",
                "客厅主灯",
                brightness=80,
                color_temperature=3000,
                config_path=cfg_path,
                http_post=fake_post,
                cooldown_seconds=0.0,
            )
            self.assertTrue(r_one["ok"])
            self.assertEqual(r_one["demo_status"], "executed")
            self.assertEqual(
                [c[1].get("attribute") for c in calls if c[0] == "device_status_control"],
                ["on_off", "brightness", "color_temperature"],
            )

            # 5. 房间所有灯批量控制（「客厅所有灯」只操作客厅 2 盏灯，不动展区射灯）
            calls.clear()
            r_room = aqara_mcp.control_demo_lighting(
                "light_off",
                "客厅所有灯",
                brightness=50,  # 关灯时必须被自动忽略
                config_path=cfg_path,
                http_post=fake_post,
                cooldown_seconds=0.0,
            )
            self.assertTrue(r_room["ok"])
            self.assertEqual(r_room["succeeded"], ["客厅主灯", "客厅灯带"])
            ctrl_calls = [c[1] for c in calls if c[0] == "device_status_control"]
            self.assertEqual(len(ctrl_calls), 2)
            self.assertTrue(all(c["attribute"] == "on_off" and c["action"] == "off" for c in ctrl_calls))

            # 6. 单独调节色温支持口语关键词「暖光」-> 3000K，缺参时追问
            r_clarify = aqara_mcp.control_demo_lighting(
                "light_adjust", "展柜射灯", config_path=cfg_path, http_post=fake_post
            )
            self.assertFalse(r_clarify["ok"])
            self.assertEqual(r_clarify["demo_status"], "clarify")

            calls.clear()
            r_adj = aqara_mcp.control_demo_lighting(
                "light_adjust",
                "展柜射灯",
                color_temperature="暖光",
                config_path=cfg_path,
                http_post=fake_post,
                cooldown_seconds=0.0,
            )
            self.assertTrue(r_adj["ok"])
            self.assertEqual(
                calls[0],
                ("device_status_control", {"device_ids": ["lt_spot"], "attribute": "color_temperature", "action": "set", "value": "3000"}),
            )

            # 7. 彩色灯带调色（支持中文“蓝色”“红色”与 #RRGGBB，并自动优先于误传色温）
            calls.clear()
            r_color = aqara_mcp.control_demo_lighting(
                "light_adjust",
                "客厅灯带",
                color="蓝色",
                color_temperature=4600,
                brightness=70,
                config_path=cfg_path,
                http_post=fake_post,
                cooldown_seconds=0.0,
            )
            self.assertTrue(r_color["ok"])
            self.assertIn("蓝色", r_color["say"])
            self.assertEqual(
                [c[1] for c in calls if c[0] == "device_status_control"],
                [
                    {"device_ids": ["lt_strip"], "attribute": "brightness", "action": "set", "value": "70"},
                    {"device_ids": ["lt_strip"], "attribute": "color", "action": "set", "value": "blue"},
                ],
            )

            # 8. 实时状态查询（关着必须如实报关着，严禁猜开着）
            def fake_status_off(url, body, headers, timeout):
                return 200, json.dumps({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "structuredContent": {
                            "outputs": [
                                ["endpoint id", "status"],
                                ["lt_strip", {"online_offline": "online", "on_off": "off", "brightness": 55, "color": "红色"}],
                            ]
                        }
                    },
                })

            r_st = aqara_mcp.control_demo_lighting(
                "status", "客厅灯带", config_path=cfg_path, http_post=fake_status_off
            )
            self.assertTrue(r_st["ok"])
            self.assertEqual(r_st["demo_status"], "queried")
            self.assertIn("关着", r_st["say"])
            self.assertNotIn("开着", r_st["say"])

    def test_o5_config_includes_demo_lighting_tool_and_prompt(self) -> None:
        cfg = o5_config_gen.build_o5_config(settings={"shop_name": "测试门店"})
        tools = {t["name"]: t for t in cfg["tools"]["custom"]["http"]}
        self.assertIn("demo_lighting", tools)
        self.assertEqual(
            tools["demo_lighting"]["parameters"]["properties"]["action"]["enum"],
            ["list", "status", "scene", "light_on", "light_off", "light_adjust"],
        )
        self.assertIn("demo_lighting", cfg["foreground"]["taskPrompt"])
        self.assertIn("边语音交流边控灯", cfg["foreground"]["taskPrompt"])

    def test_web_demo_lighting_tool_endpoint_records_trace_and_keeps_session(self) -> None:
        from greeter import notifier, presets, web_server

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            aqara_mcp.save_aqara_config(
                {
                    "mcp_url": "https://mcp.example.com/aqara",
                    "token": "web-demo-secret",
                    "demo_lighting_enabled": True,
                    "demo_scenes": [{"id": "sc_warm", "name": "暖光模式"}],
                    "demo_lights": [{"id": "lt_1", "name": "客厅主灯", "room": "客厅", "device_type": "Light"}],
                },
                config_path=data_dir / "aqara_mcp.json",
            )
            ended: list[str] = []
            with storage.GreeterStorage(data_dir / "greeter.db") as st:
                ctx = web_server.WebAppContext(
                    storage=st,
                    notifier=notifier.Notifier(),
                    presets_module=presets,
                    on_end_session=lambda s: ended.append(s),
                    data_dir=data_dir,
                )
                srv = web_server.create_web_server(ctx, host="127.0.0.1", port=0)
                srv.start_background()
                try:
                    import urllib.request

                    base = f"http://127.0.0.1:{srv.bound_port}"
                    req = urllib.request.Request(
                        url=f"{base}/api/tools/demo_lighting",
                        data=json.dumps({"action": "list"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["ok"])
                    self.assertEqual(body["demo_status"], "ready")
                    self.assertEqual(body["scenes"], ["暖光模式"])
                    # 演示控灯绝不触发挂断/结束会话
                    self.assertEqual(ended, [])
                    traces = st.list_model_traces(limit=5)
                    self.assertTrue(any(t["tool_name"] == "demo_lighting" for t in traces))
                finally:
                    srv.shutdown()

    def test_post_shop_scene_auto_returns_to_standby_unless_busy(self) -> None:
        import time
        from greeter import notifier, presets, web_server

        ended: list[str] = []
        with storage.GreeterStorage(":memory:") as st:
            ctx = web_server.WebAppContext(
                storage=st,
                notifier=notifier.Notifier(),
                presets_module=presets,
                on_end_session=lambda s: ended.append(s),
                is_active_fn=lambda: True,
                get_session_id_fn=lambda: 42,
            )
            # 无新业务活动时：播报缓冲结束后自动回归待机
            ctx.schedule_post_shop_scene_end("open_shop", delay_seconds=0.06)
            time.sleep(0.15)
            self.assertEqual(len(ended), 1)
            self.assertIn("open_shop", ended[0])

            # 若期间顾客继续查价/控灯，自动取消回归待机，不打断交互
            ended.clear()
            ctx.schedule_post_shop_scene_end("open_shop", delay_seconds=0.08)
            ctx.record_trace(
                stage="o5_tool_call",
                model_name="MiniCPM-o-5.0",
                deployment="test",
                tool_name="lookup_catalog",
            )
            time.sleep(0.15)
            self.assertEqual(ended, [])


if __name__ == "__main__":
    unittest.main()
