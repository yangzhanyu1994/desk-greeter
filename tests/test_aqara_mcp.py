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

    def test_o5_config_includes_run_shop_scene(self) -> None:
        cfg = o5_config_gen.build_o5_config(settings={"shop_name": "Aqara 测试店"})
        tools = {t["name"]: t for t in cfg["tools"]["custom"]["http"]}
        self.assertIn("run_shop_scene", tools)
        self.assertEqual(
            tools["run_shop_scene"]["parameters"]["properties"]["action"]["enum"],
            ["open_shop", "close_shop"],
        )
        self.assertIn("早上好松果", cfg["foreground"]["taskPrompt"])
        self.assertIn("松果，下班了", cfg["foreground"]["taskPrompt"])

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


if __name__ == "__main__":
    unittest.main()
