"""在合成商品库和真实本机 HTTP 工具上复现错型、错价与改价竞争。"""
from __future__ import annotations

import json
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from greeter import quotes, web_server
from greeter.storage import GreeterStorage
from tools import eval_benchmark


class QuoteTests(unittest.TestCase):
    def setUp(self):
        self.store = GreeterStorage(":memory:")
        self.addCleanup(self.store.close)
        self.add = self.store.add_catalog_item

    def lookup(self, q):
        return web_server.lookup_quote(self.store, q)

    def test_only_accessory_never_prices_host_or_bare_model(self):
        for host, model, part, category in (
            ("语音伴侣", "H1", "底座", "配件"),
            ("语音伴侣", "H1", "底座", ""),
            ("网关", "M200", "支架", "网关"),
            ("窗帘电机", "C200", "传动箱", "配件"),
            ("窗帘电机", "C200", "专用小零件", "窗帘配件"),
        ):
            with self.subTest(part=part, category=category):
                self.store.replace_catalog_items([])
                title = host + model + part
                row = self.add(title, category=category, price="38元/个")
                for q in (host + model, model, host + " " + model + " 多少钱"):
                    answer = self.lookup(q)
                    self.assertFalse(answer.verified, q)
                    self.assertNotIn("38元", str(answer))
                if part != "专用小零件":
                    self.assertTrue(self.lookup(title).verified)
                pic = {"name": title}
                self.assertFalse(web_server._review_visual(self.store, pic, host + model, [row]).verified)

    def test_accessory_cannot_replace_host_and_explicit_accessory_still_works(self):
        host = self.add("语音伴侣 H1", category="音箱", price="299元/个")
        base = self.add("语音伴侣 H1 底座", category="配件", price="38元/个")
        self.assertFalse(self.lookup("H1").verified)
        self.assertEqual(self.lookup("语音伴侣 H1").item, host)
        self.assertEqual(self.lookup("H1 底座").item, base)
        self.assertFalse(quotes.verify_quote(self.store, "语音伴侣 H1", [base]).verified)
        self.add("语音伴侣 H1", category="音箱", price="399元/个")
        self.assertFalse(self.lookup("语音伴侣 H1").verified)

    def test_named_accessory_without_model_and_bundle(self):
        self.add("磁吸手机支架", category="配件", price="45元/个")
        self.assertTrue(self.lookup("磁吸手机支架").verified)
        self.add("智能窗帘电机 C3（带传动箱）", category="窗帘电机", price="699元/套")
        self.assertTrue(self.lookup("窗帘电机 C3").verified)
        self.assertFalse(self.lookup("C3 传动箱").verified)

    def test_new_conflicting_row_invalidates_card_without_price_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = web_server.WebAppContext(self.store, data_dir=Path(tmp))
            ctx.set_last_matched_item(self.add("网关 M200", price="499元/个"))
            self.assertIsNotNone(ctx.get_last_matched_item())
            self.add("网关 M200", price="599元/个")
            self.assertIsNone(ctx.get_last_matched_item())
            self.assertFalse(self.lookup("网关 M200").verified)

    def test_no_substring_with_missing_or_later_sku(self):
        for wrong, q in [("H1M", "H1"), ("M200", "M2"), ("FP2", "P2"), ("D200i", "D200"),
                         ("H100", "H1"), ("H1 Pro", "H1"), ("H1-M", "H1"), ("X1+", "X1"),
                         ("H1 Pro Max", "H1 Pro"), ("H1 Pro+", "H1 Pro"), ("X1 Lite", "X1"),
                         ("H1 - M", "H1"), ("H1–M", "H1")]:
            with self.subTest(q=q, wrong=wrong):
                self.store.replace_catalog_items([])
                self.add("网关" + wrong, price="499元", aliases=q, highlights="兼容" + q)
                for text in (q, "网关 " + q, "网关" + q, "请问网关" + q + "多少钱"):
                    self.assertEqual(self.store.search_catalog(text), [])
                    self.assertFalse(self.lookup(text).verified)
                    self.assertEqual(web_server._search_catalog_from_speech(self.store, text), [])
                target = self.add("网关" + q, price="199元/个")
                self.assertEqual(self.lookup("网关" + q).item["id"], target["id"])
                self.assertEqual(self.lookup("网关" + wrong).item["price"], "499元")

    def test_before_limit_and_unicode(self):
        for i in range(30):
            self.add(f"网关M2{i}", price="499元", aliases="M2")
        target = self.add("网关M2", price="¥299")
        self.assertEqual(self.store.search_catalog("网关ｍ２", limit=1)[0]["id"], target["id"])
        self.assertTrue(self.lookup("请问网关ｍ２多少钱？").verified)

    def test_spaced_model_and_incomplete_tokens(self):
        self.add("网关 M200", price="499元")
        for text in ("网关M 2", "网关 M 2", "M 2", "M", "2", "网关 2"):
            self.assertFalse(self.lookup(text).verified, text)
        self.assertTrue(self.lookup("网关 M 2 0 0").verified)
        self.add("开关 H1M", price="199元")
        self.assertTrue(self.lookup("开关 H 1 M").verified)
        self.assertFalse(self.lookup("开关 H 1").verified)

    def test_identical_duplicate_records_and_last_price_invalidation(self):
        self.add("语音伴侣H1", price="299元/个")
        self.add("语音伴侣H1", price="299元/个")
        result = self.lookup("语音伴侣 H1")
        self.assertTrue(result.verified)
        with tempfile.TemporaryDirectory() as tmp:
            ctx = web_server.WebAppContext(self.store, data_dir=Path(tmp))
            ctx.set_last_matched_item(result.item)
            self.assertIsNotNone(ctx.get_last_matched_item())
            self.store.update_catalog_item(result.item["id"], price="399元/个")
            self.assertIsNone(ctx.get_last_matched_item())
        self.assertFalse(self.lookup("语音伴侣 H1").verified)

    def test_same_code_different_category(self):
        switch = self.add("智能墙壁开关 H1（零火版）", price="99元", highlights="可联动语音伴侣")
        self.assertFalse(self.lookup("语音伴侣 H1").verified)
        self.assertFalse(eval_benchmark._expected_identity(switch, "H1", "语音伴侣"))
        target = self.add("Aqara语音伴侣H1", price="299元/个")
        self.assertEqual(self.lookup("语音伴侣 H1").item["id"], target["id"])
        self.assertEqual(self.lookup("H1").flag, "ambiguous_match")
        self.assertFalse(self.lookup("H1 还是 H1M").verified)
        self.assertNotIn("299元", str(self.lookup("H1").items))

    def test_no_cross_category_alias_or_photo(self):
        self.add("墙壁开关 H1", aliases="兼容语音伴侣,语音伴侣H1", price="199元")
        self.assertFalse(self.lookup("语音伴侣H1").verified)
        rec = {"name": "墙壁开关 H1"}
        rows, _ = web_server._match_catalog_from_vision(self.store, rec)
        self.assertFalse(web_server._review_visual(self.store, rec, "语音伴侣多少钱", rows).verified)
        self.assertTrue(web_server._review_visual(self.store, rec, "这个多少钱", rows).verified)

    def test_review_detects_omitted_candidates(self):
        row = self.add("智能墙壁开关 H1", price="129元")
        self.add("语音伴侣 H1", price="299元")
        self.assertFalse(quotes.verify_quote(self.store, "H1", [row]).verified)

    def test_range_question_lists_names_without_handing_out_prices(self):
        self.add("智能窗帘电机 E1", price="399元")
        self.add("智能窗帘电机 C3", price="699元")
        q = "窗帘电机有几种"
        checked = quotes.checked_reply(q, "今天 C3 只要99元", self.lookup(q))
        self.assertIn("C3", checked)
        self.assertIn("E1", checked)
        self.assertNotIn("元", checked)

    def test_preserve_non_price_descriptions(self):
        self.add("门窗传感器 T1", price="129元")
        question = "门窗传感器 T1 有什么功能"
        draft = "T1 可以识别门窗开合。"
        self.assertEqual(quotes.checked_reply(question, draft, self.lookup(question)), draft)

    def test_duplicate_prices_and_ambiguous_spec(self):
        self.add("网关 M2", price="100元")
        self.add("网关 M2", price="200元")
        self.assertEqual(self.lookup("网关M2").flag, "ambiguous_match")
        self.add("插座T1 单键", price="90元")
        self.add("插座T1 双键", price="120元")
        self.assertFalse(self.lookup("插座 T1").verified)
        self.assertEqual(self.lookup("插座T1双键").item["price"], "120元")

    def test_alias_cannot_hide_mismatched_model_or_compatible_item(self):
        self.add("网关M200", aliases="M2", category="M2", highlights="替代 M2", price="88元")
        self.add("无线模组", aliases="Z30", price="19元")
        self.assertFalse(self.lookup("M2").verified)
        self.assertEqual(self.lookup("无线模组 Z30").item["price"], "19元")

    def test_no_fuzzy_fallback_on_explicit_or_conflicting_model(self):
        self.add("网关M200", aliases="多模网关", price="499元")
        rec = {"name": "网关M2", "aliases": "多模网关", "highlights": "网关M200"}
        self.assertFalse(web_server._match_catalog_from_vision(self.store, rec)[0])
        rec["name"] = "网关 M200"
        rows, _ = web_server._match_catalog_from_vision(self.store, rec)
        self.assertFalse(web_server._review_visual(self.store, rec, "网关M2", rows).verified)
        self.assertTrue(web_server._review_visual(self.store, rec, "这个多少钱", rows).verified)

    def test_review_distrusts_candidates(self):
        row = self.add("网关 M2", price="299元/个")
        for patch_data in (dict(price="99元"), dict(name="网关 M1"), dict(id=123),
                           dict(stock_status="售罄")):
            self.assertFalse(quotes.verify_quote(self.store, "网关M2", [{**row, **patch_data}]).verified)
        self.store.update_catalog_item(row["id"], enabled=False)
        self.assertEqual(quotes.verify_quote(self.store, "网关 M2", [row]).flag, "quote_changed")
        self.assertFalse(self.lookup("网关M2").verified)

    def test_never_guess_incomplete_or_conditional_prices(self):
        for price in ("", "面议", "待确认", "预估100元", "需评估", "100-300元", "0元起", "99元，原价299元"):
            self.store.replace_catalog_items([dict(name="网关M2", price=price)])
            result = self.lookup("网关M2")
            self.assertEqual(result.flag, "fallback_unpriced", price)
            self.assertNotIn("price", result.items[0])
        for price in ("0元", "299元/个", "22.50元", "¥35", "699元/套", "199元/Pcs"):
            self.store.replace_catalog_items([dict(name="网关M2", price=price)])
            self.assertIn(price, self.lookup("网关M2").speech)

    def test_drafts_and_notes_cannot_override_price(self):
        self.add("门窗传感器T1", price="129元/个", highlights="特价99元")
        quote = self.lookup("门窗传感器T1")
        self.assertNotIn("99元", str(quote))
        for draft in ("今天只要九十九元。", "129元/套", "免费赠送。", "T1M 只卖129元/个", "129元，打八折"):
            self.assertEqual(quotes.checked_reply("什么价", draft, quote), "「门窗传感器T1」店内标价129元/个，目前在售。")

    def test_release_regressions_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = GreeterStorage(Path(tmp) / "test.db")
            self.addCleanup(st.close)
            screen = []
            ctx = web_server.WebAppContext(st, data_dir=Path(tmp), on_catalog_matched=screen.append)
            server = web_server.create_web_server(ctx, "127.0.0.1", 0)
            server.start_background()
            self.addCleanup(server.shutdown)

            def post(endpoint, **data):
                url = f"http://127.0.0.1:{server.bound_port}/api/{endpoint}"
                req = urllib.request.Request(url, data=json.dumps(data).encode(),
                                             headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return json.load(resp)

            row = st.add_catalog_item("网关 M200", price="499元/个")
            good = post("tools/lookup_catalog", query="网关M200")
            self.assertTrue(good["quote_verified"])
            self.assertIn("499元/个", good["quote_text"])
            for q in ("网关M2", "网关 M2", "", "传感器", "网关M200和M2"):
                res = post("tools/lookup_catalog", query=q)
                self.assertFalse(res["quote_verified"])
                self.assertNotIn("499元", str(res))
                self.assertIsNone(ctx.get_last_matched_item())
            self.assertEqual(len(screen), 1)
            with patch.object(web_server.ocr_importer, "chat_reception_reply",
                              return_value={"ok": True, "reply": "今天九十九元"}):
                res = post("sim/chat", message="网关M200多少钱")
                self.assertIn("499元/个", res["reply"])
                self.assertNotIn("九十九", res["reply"])

            def change_price(**kwargs):
                st.update_catalog_item(row["id"], price="399元/个")
                return {"ok": True, "reply": "499元/个"}

            with patch.object(web_server.ocr_importer, "chat_reception_reply", side_effect=change_price):
                res = post("sim/chat", message="网关M200多少钱")
                self.assertEqual(res["guardrail_flag"], "quote_changed")
                self.assertNotIn("499元", str(res))
                self.assertIsNone(ctx.get_last_matched_item())

            # 主机/配件防混报：只录 C200 传动箱，问 C200 电机不得误报 50 元配件价
            st.add_catalog_item("C200 传动箱", price="50元/个")
            acc_res = post("tools/lookup_catalog", query="C200 电机")
            self.assertFalse(acc_res["quote_verified"])
            self.assertNotIn("50元", str(acc_res))

            # 迟到结果不得覆盖新查询卡片
            t1 = st.add_catalog_item("门窗传感器 T1", price="129元/个")
            old_seq, old_sid = ctx.begin_lookup()
            new_seq, new_sid = ctx.begin_lookup()
            self.assertTrue(ctx.set_last_matched_item(t1, seq=new_seq, session_id=new_sid))
            self.assertFalse(ctx.set_last_matched_item(row, seq=old_seq, session_id=old_sid))
            self.assertEqual(ctx.get_last_matched_item()["name"], "门窗传感器 T1")

            # 多品一次独立核价：M200 与 C200 均精准核验，网关 M2 仍严格拦截不串价
            st.add_catalog_item("智能隐形窗帘电机C200", price="499元/个")
            multi = post(
                "tools/lookup_catalog",
                query="网关 M200",
                queries=["网关 M200", "C200 窗帘电机", "网关 M2"],
            )
            self.assertTrue(multi["ok"])
            self.assertTrue(multi["quote_verified"])
            self.assertEqual(len(multi["results"]), 3)
            self.assertTrue(multi["results"][0]["quote_verified"])
            self.assertTrue(multi["results"][1]["quote_verified"])
            self.assertFalse(multi["results"][2]["quote_verified"])
            self.assertEqual(multi["results"][2]["guardrail_flag"], "fallback_not_found")
            self.assertIn("网关 M200", multi["quote_text"])
            self.assertIn("智能隐形窗帘电机C200", multi["quote_text"])

            # 包装盒带宣传副标题或 OCR 小字错别字（如“阿关 M200 智能家庭控制中枢”）仍可按唯一型号精准核价
            box_res = post("tools/lookup_catalog", query="网关 M200 智能家居控制中枢", from_vision=True)
            self.assertTrue(box_res["quote_verified"])
            self.assertIn("399元/个", box_res["quote_text"])

            ocr_typo = post("tools/lookup_catalog", query="阿关 M200 智能家庭控制中枢", from_vision=True)
            self.assertTrue(ocr_typo["quote_verified"])
            self.assertIn("399元/个", ocr_typo["quote_text"])

            # 存在明确品类冲突时严禁借唯一型号回退（如拿“墙壁开关 M200”套“网关 M200”）
            conflict_res = post("tools/lookup_catalog", query="墙壁开关 M200", from_vision=True)
            self.assertFalse(conflict_res["quote_verified"])

            # 同款同价仅不同颜色（如语音伴侣H1 黑色/白色均 299元/个）不追问颜色，直接报真价；带颜色问也能命中
            st.add_catalog_item("语音伴侣H1", aliases="黑色", category="无线遥控类", price="299元/个", highlights="规格：黑色；无线遥控器")
            st.add_catalog_item("语音伴侣H1", aliases="白色", category="无线遥控类", price="299元/个", highlights="规格：白色；无线遥控器")
            h1_plain = post("tools/lookup_catalog", query="语音伴侣 H1", from_vision=True)
            self.assertTrue(h1_plain["quote_verified"])
            self.assertIn("299元/个", h1_plain["quote_text"])
            h1_black = post("tools/lookup_catalog", query="语音伴侣 H1 黑色", from_vision=True)
            self.assertTrue(h1_black["quote_verified"])
            self.assertIn("299元/个", h1_black["quote_text"])

            # 门窗传感器多价候选时，澄清话术列出不含价格的候选品名供模型对照盒子大字追问
            st.add_catalog_item("多维状态传感器P100", category="门窗传感器", price="209元/个")
            door_amb = post("tools/lookup_catalog", query="门窗传感器", from_vision=True)
            self.assertFalse(door_amb["quote_verified"])
            self.assertEqual(door_amb["guardrail_flag"], "ambiguous_match")
            self.assertIn("门窗传感器 T1", door_amb["quote_text"])
            self.assertIn("多维状态传感器P100", door_amb["quote_text"])
            self.assertNotIn("209", door_amb["quote_text"])
            self.assertNotIn("129", door_amb["quote_text"])
