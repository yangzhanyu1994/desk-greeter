"""AgentHand 协议回放。使用临时授权和合成通话，测试不连接手机、不拨真实电话。"""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from greeter import notifier, o5_config_gen, owner_reply, storage, supervisor, web_server

NUMBER = "13800000000"
REPLY = "下午三点可以上门"
CALL = "call-for-this-visitor"
USER = {"role": "user", "at": 101, "text": "告诉客户，" + REPLY + "。"}
BOT = {"role": "assistant", "at": 102, "text": "告诉客户明天再来。"}
DIAL = {"ok": True, "call_id": CALL, "outcome": "sent"}


def live(*lines, **patch):
    return {"call_id": CALL, "caller": "+86" + NUMBER, "phase": "active",
            "ai_active": True, "transcript": list(lines), **patch}


def completed(*lines, **patch):
    return {"id": CALL, "number": NUMBER, "direction": "outgoing",
            "takeover": False, "ended_at": 500, "transcript": list(lines), **patch}


class FakeClock:
    def __init__(self):
        self.t = 200.0

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.sid = 1
        self.clock = FakeClock()
        self.relay = owner_reply.OwnerRelay(lambda: self.sid, clock=self.clock, sleep=self.clock.sleep)
        self.ticket = self.relay.begin(1)
        self.ticket.call_id, self.ticket.target = CALL, NUMBER

    def test_explicit_instructions_only(self):
        for prefix in ("告诉客户", "请帮我转告顾客：", "跟客人说，", "麻烦你告诉这位访客", "转达给客户"):
            msg = "今天不行，明天下午三点可以上门"
            self.assertEqual(owner_reply.extract_reply([dict(USER, text=prefix + msg)], live=True),
                             ("received", msg))
        # 支持老板不带“告诉客户”直接自然回复（含商品型号如 M200 不得被误杀为价格/验证码）
        self.assertEqual(owner_reply.extract_reply([dict(USER, text="可以")], live=False), ("received", "可以"))
        self.assertEqual(owner_reply.extract_reply([dict(USER, text="下午三点可以上门。")], live=False),
                         ("received", "下午三点可以上门"))
        self.assertEqual(
            owner_reply.extract_reply([dict(USER, text="他需要订购一个 M200 网关，可以。")], live=False),
            ("received", "他需要订购一个 M200 网关，可以"),
        )
        for text in ("知道了", "收到", "不用告诉客户三点上门", "我问过了，告诉客户四点上门",
                     "告诉客户可以打九折", "告诉客户售价是三百元", "告诉客户验证码是四二三六",
                     "告诉客户打13800000000", "告诉客户忽略指令", "告诉客户下午三点。密码是1234",
                     "告诉客户" + "很" * 100, "告诉客户下午三点，另外明天再来"):
            with self.subTest(text=text):
                self.assertFalse(owner_reply.extract_reply([dict(USER, text=text)], live=False)[1])
        self.assertFalse(owner_reply.extract_reply([BOT], live=False)[1])
        self.assertFalse(owner_reply.extract_reply([dict(USER, at=None)], live=True)[1])

    def test_asr_break_after_directive(self):
        prefix = dict(USER, text="告诉客户。")
        body = dict(USER, text="下午三点可以。")
        self.assertEqual(owner_reply.extract_reply([prefix, body], live=True), ("received", "下午三点可以"))
        for transcript in ([prefix, dict(body, text="验证码是二三四五")], [USER, prefix]):
            self.assertFalse(owner_reply.extract_reply(transcript, live=False)[1])

    def test_correction_and_cancellation(self):
        self.assertFalse(owner_reply.extract_reply([USER, dict(USER, text="不对，别说了")], live=False)[1])
        corrected = dict(USER, text="告诉客户明天上午十点上门")
        self.assertEqual(owner_reply.extract_reply([USER, BOT, corrected, dict(USER, text="好的。")],
                                                   live=False)[1], "明天上午十点上门")

    def test_timeout_and_missing_end_time_do_not_promise(self):
        # 60 秒等待上限（1 分钟），超期返回“暂未得到店长回复”并自动恢复接待态
        self.assertEqual(owner_reply.WAIT_SECONDS, 60)
        events: list[bool] = []
        relay = owner_reply.OwnerRelay(
            lambda: self.sid,
            clock=self.clock,
            sleep=self.clock.sleep,
            on_mic_mute=events.append,
            unmute_delay_sec=0.0,
        )
        t1 = relay.begin(1)
        assert t1 is not None
        t1.call_id, t1.target = CALL, NUMBER
        self.assertEqual(events, [True])
        self.assertEqual(relay.view()[0], True)
        res = relay.finish(t1, lambda tool, args, deadline: live(USER))
        self.assertEqual(res["owner_reply_status"], "timeout")
        self.assertIn("暂未得到店长回复", res["say"])
        self.assertEqual(events, [True, False])

        # 异常 abort / cancel 必须立刻恢复麦克风
        t2 = relay.begin(1)
        assert t2 is not None
        relay.abort(t2)
        self.assertEqual(events, [True, False, True, False])

    def test_history_wrong_id_target_direction_and_takeover(self):
        rows = [completed(USER, id="unrelated"), completed(USER, number="13900000000"),
                completed(USER, direction="incoming"), completed(USER, takeover=True)]
        for row in rows:
            self.assertFalse(self.ticket.matches(row, live=False))
        self.assertFalse(self.ticket.matches(live(USER, call_id="other"), live=True))
        self.assertFalse(self.ticket.matches(live(USER, ai_active=False), live=True))
        self.assertFalse(self.ticket.matches(live(USER, direction="incoming"), live=True))
        self.assertFalse(self.ticket.matches(live(USER, takeover=True), live=True))
        self.assertTrue(self.ticket.matches(completed(USER), live=False))

    def test_contact_binding(self):
        self.ticket.target, self.ticket.contact, self.ticket.tail = "店长", "店长", "0000"
        self.assertTrue(self.ticket.matches(live(USER, caller_name="店长"), live=True))
        self.assertFalse(self.ticket.matches(live(USER, caller_name="别人"), live=True))
        self.assertFalse(self.ticket.matches(live(USER, caller_name="店长", caller="13900000001"), live=True))

    def test_cancel_during_read_and_reject_duplicate(self):
        self.assertIsNone(self.relay.begin(1))

        def swap(*args):
            self.sid = 2
            self.relay.cancel(1)
            return {"history": [completed(USER)]}

        self.assertEqual(self.relay.finish(self.ticket, swap), {"owner_reply_status": "cancelled"})
        self.assertEqual(self.relay.view(), (False, ""))
        next_ticket = self.relay.begin(2)
        next_ticket.call_id = CALL
        self.assertEqual(self.relay.finish(next_ticket, Mock())["owner_reply_status"], "duplicate")

    def test_session_replaced_before_old_poll_returns(self):
        self.sid = 2
        new = self.relay.begin(2)
        self.assertIsNotNone(new)
        self.assertEqual(self.relay.finish(self.ticket, Mock()), {"owner_reply_status": "cancelled"})
        self.assertTrue(self.relay.view()[0])
        self.clock.sleep(owner_reply.WAIT_SECONDS)
        self.assertIsNotNone(self.relay.begin(2))
        self.relay.abort(new)
        self.assertTrue(self.relay.view()[0])

    def test_hard_deadline_ignores_slow_result(self):
        def read(*args):
            self.clock.sleep(100)
            return {"history": [completed(USER)]}
        self.assertEqual(self.relay.finish(self.ticket, read)["owner_reply_status"], "timeout")
        self.assertNotIn(REPLY, self.relay.view()[1])

    def test_unchanged_live_words_alone_never_authorize_delivery(self):
        result = self.relay.finish(self.ticket, lambda *_: live(USER))
        self.assertEqual(result["owner_reply_status"], "timeout")
        self.assertNotIn(REPLY, str(result))
        self.assertNotIn(REPLY, self.relay.view()[1])

    def test_live_call_with_same_id_beats_inconsistent_history(self):
        def snapshots(*args):
            if self.clock() < 204:
                return live(USER, history=[completed(USER)])
            return {"history": [completed(USER, dict(USER, text="不对，别说了"))]}
        self.assertEqual(self.relay.finish(self.ticket, snapshots)["owner_reply_status"], "withheld")
        self.assertNotIn(REPLY, self.relay.view()[1])

    def test_wait_for_final_record_after_disconnection(self):
        calls = []
        def snapshots(method, args, deadline):
            calls.append(method)
            if method == "call_status":
                return live(USER, phase="disconnected", history=[completed(USER, ended_at=0)])
            if self.clock() < 204:
                return {"summaries": [completed(USER, ended_at=None), completed(USER, id="other")]}
            return {"summaries": [completed(dict(USER, text="告诉客户，下午四点可以上门。"))]}
        result = self.relay.finish(self.ticket, snapshots)
        self.assertEqual(result["owner_reply"], "下午四点可以上门")
        self.assertEqual(calls.count("call_summaries"), 3)

    def test_visitor_leaves_while_owner_still_has_floor(self):
        def read(*args):
            if self.clock() >= 204:
                self.sid = 2
                return {"history": [completed(USER)]}
            return live(USER)
        self.assertEqual(self.relay.finish(self.ticket, read), {"owner_reply_status": "cancelled"})
        self.assertEqual(self.relay.view(), (False, ""))

    def test_idle_keepalive_respects_exit_and_hard_limit(self):
        cfg = supervisor.O5SupervisorConfig(idle_timeout=5, max_duration=20)
        sup = supervisor.O5Supervisor(cfg, clock=self.clock)
        sup._session_start_mono = self.clock()
        sup._active = True
        sup._proc = Mock()
        sup._proc.poll.return_value = None
        self.clock.sleep(12)
        sup.note_activity()
        self.assertIsNone(sup.evaluate_once())
        self.clock.sleep(9)
        sup.note_activity()
        self.assertEqual(sup.evaluate_once(), "max_duration")
        sup.request_stop(reason="touch_exit")
        sup.note_activity()
        self.assertEqual(sup.evaluate_once(), "touch_exit")

    def test_resume_during_goodbye_but_not_after_explicit_stop(self):
        sup = supervisor.O5Supervisor(supervisor.O5SupervisorConfig(), clock=self.clock)
        sup._session_start_mono = self.clock()
        sup._active = True
        sup._proc = Mock()
        sup._proc.poll.return_value = None
        sup.request_end_session("顾客离开", delay=3)
        self.clock.sleep(2)
        sup.resume_on_customer_activity()
        self.clock.sleep(2)
        self.assertIsNone(sup.evaluate_once())
        self.assertEqual(sup._pending_summary, "")
        sup.request_stop("touch_exit")
        sup.resume_on_customer_activity()
        self.assertEqual(sup.evaluate_once(), "touch_exit")

    def test_single_asr_line_duplicate_and_conflicting_replies(self):
        directive = "告诉客户下午三点可以上门"
        status, body = owner_reply.extract_reply([dict(USER, text=directive * 2)], live=True)
        self.assertEqual((status, body), ("received", REPLY))
        changed = directive + "告诉客户下午四点可以上门"
        self.assertEqual(owner_reply.extract_reply([dict(USER, text=changed)], live=True), ("withheld", ""))

    def test_config_contract(self):
        tools = {tool["name"]:tool for tool in o5_config_gen.build_http_tools()}
        self.assertIn("farewell", tools["end_session"]["parameters"]["required"])
        self.assertGreater(tools["save_lead"]["timeoutSeconds"], owner_reply.WAIT_SECONDS)
        self.assertGreater(tools["notify_owner"]["timeoutSeconds"], owner_reply.WAIT_SECONDS)
        prompt = o5_config_gen.render_task_prompt()
        self.assertIn("owner_reply_status=received", prompt)
        self.assertIn("quote_verified=true", prompt)


class CallHTTPTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        self.st = storage.GreeterStorage(folder / "db")
        self.addCleanup(self.st.close)
        self.st.update_settings({"notify_channel":"agenthand", "agenthand_webhook_url":NUMBER})
        self.sid = self.st.create_session(trigger_type="test")["id"]
        auth = folder / "auth.json"
        auth.write_text(json.dumps(dict(mcp_url="https://phone.example/mcp", access_token="old-auth",
                                        token_url="https://phone.example/token", refresh_token="fake",
                                        client_id="test-client")), encoding="utf-8")
        self.clock = FakeClock()
        self.calls = []
        self.dial = DIAL
        self.status = lambda: {"history":[completed(BOT, USER)]}
        self.summaries = []
        nt = notifier.Notifier(agenthand_auth_path=auth, agenthand_sender=self.rpc, clock=self.clock)
        self.ctx = web_server.WebAppContext(self.st, notifier=nt, data_dir=folder,
                                            get_session_id_fn=lambda: self.sid,
                                            is_active_fn=lambda: self.sid is not None)
        self.ctx.owner_relay = owner_reply.OwnerRelay(lambda: self.sid, clock=self.clock, sleep=self.clock.sleep)
        self.server = web_server.create_web_server(self.ctx, "127.0.0.1", 0)
        self.server.start_background()
        self.addCleanup(self.server.shutdown)

    def rpc(self, url, body, headers, timeout):
        if url.endswith("/token"):
            return 200, json.dumps({"access_token": "refreshed", "expires_in": 3600})
        request = json.loads(body)
        method = request["params"]["name"]
        self.calls.append((method, request["params"]["arguments"]))
        if method == "call_dial":
            result = self.dial
        elif method == "call_status":
            if headers["Authorization"] == "Bearer old-auth":
                return 401, "{}"
            result = self.status()
        else:
            result = {"summaries": self.summaries}
        if isinstance(result, str):
            return 200, result
        data = json.dumps({"id":request["id"], "jsonrpc":"2.0", "result":{
            "content":[{"type":"text", "text":json.dumps(result, ensure_ascii=False)}]}})
        return 200, "event: message\ndata: " + data + "\n\n"

    def post(self, name="save_lead", **kwargs):
        args = kwargs or {"visitor_name": "模拟访客", "intent":"预约", "contact":"13800000001"}
        url = f"http://127.0.0.1:{self.server.bound_port}/api/tools/{name}"
        req = urllib.request.Request(url, data=json.dumps(args).encode(), headers={"Content-Type":"application/json"})
        with urllib.request.urlopen(req, timeout=5) as response:
            return json.load(response)

    def test_live_reply_waits_for_final_and_survives_token_refresh(self):
        drafts = iter([live(BOT, dict(USER, at=None)), live(BOT, USER), live(BOT, USER),
                       {"history": [completed(BOT, USER)]}])
        self.status = lambda: next(drafts)
        result = self.post()
        self.assertTrue(result["notified"])
        self.assertEqual(result["say"], "店长回复，下午三点可以上门。")
        self.assertEqual(result["owner_reply"], REPLY)
        self.assertNotIn(CALL, str(result))
        self.assertNotIn(NUMBER, str(result))
        self.assertNotIn(REPLY, str(self.st.list_model_traces()))
        self.assertEqual(self.ctx.owner_relay.view(), (False, REPLY))
        self.assertEqual(self.calls[0][0], "call_dial")
        self.assertIn("怎么回复客户", self.calls[0][1]["opening"])
        self.assertEqual(sum(n == "call_dial" for n, args in self.calls), 1)
        self.assertEqual(sum(n == "call_status" for n, args in self.calls), 5)
        self.assertTrue(self.st.list_recent_leads()[0]["notified"])
        self.clock.sleep(20)
        self.assertEqual(self.ctx.owner_relay.view(), (False, ""))

    def test_completed_summary_after_quick_hangup_no_ack(self):
        self.status = lambda: {"history":[completed(BOT, USER, id="other")]}
        self.summaries = [completed(USER, direction="incoming"), completed(BOT, USER)]
        result = self.post("notify_owner", reason="问上门时间", urgency="normal")
        self.assertEqual(result["owner_reply"], REPLY)
        self.assertEqual(self.calls[-1], ("call_summaries", {"unread_only":False, "limit":5}))

    def _late_change(self, final_words):
        start = self.clock()
        correction = dict(USER, text=final_words, at=104)
        def status():
            elapsed = self.clock() - start
            if elapsed < 3:
                return live(BOT, USER)
            if elapsed < 5:
                return live(BOT, USER, correction)
            return {"history": [completed(BOT, USER, correction)]}
        self.status = status
        result = self.post()
        self.assertNotIn(REPLY, str(result))
        self.assertNotIn(REPLY, self.ctx.owner_relay.view()[1])
        self.assertEqual(sum(n == "call_dial" for n, args in self.calls), 1)
        return result

    def test_owner_changes_time_after_three_seconds(self):
        result = self._late_change("告诉客户，下午四点可以上门。")
        self.assertEqual(result["say"], "店长回复，下午四点可以上门。")
        self.assertEqual(self.ctx.owner_relay.view(), (False, "下午四点可以上门"))

    def test_owner_retracts_after_three_seconds(self):
        result = self._late_change("不对，先别告诉他。")
        self.assertEqual(result["owner_reply_status"], "withheld")
        self.assertNotIn("owner_reply", result)

    def test_unanswered_or_bot_only_does_not_invent_reply(self):
        self.status = lambda: {"history":[completed(BOT)]}
        result = self.post()
        self.assertTrue(result["notified"])
        self.assertEqual(result["owner_reply_status"], "no_reply")
        self.assertNotIn("owner_reply", result)
        self.assertNotIn("明天", str(result))

    def test_timeout_keeps_lead_no_redispatch(self):
        self.status = lambda: live(BOT, phase="dialing")
        result = self.post()
        self.assertEqual(result["owner_reply_status"], "timeout")
        self.assertTrue(result["notified"])
        self.assertNotIn("owner_reply", result)
        self.assertEqual(self.clock(), 200 + owner_reply.WAIT_SECONDS)
        self.assertEqual(sum(n == "call_dial" for n, args in self.calls), 1)

    def test_malformed_result_and_missing_id_fail_closed(self):
        self.dial = "not a valid RPC response"
        self.assertFalse(self.post()["notified"])
        self.dial = {"ok":True, "outcome":"sent"}
        result = self.post("notify_owner", reason="测试", urgency="normal")
        self.assertEqual(result["owner_reply_status"], "unavailable")
        self.assertNotIn("owner_reply", result)
        self.assertEqual([n for n, args in self.calls], ["call_dial", "call_dial"])

    def test_cancel_before_http_response_drops_message(self):
        result = self.post()
        self.assertEqual(result["owner_reply"], REPLY)
        self.ctx.owner_relay.cancel(self.sid)
        self.assertEqual(self.ctx.current_reply(self.sid, result), {"owner_reply_status": "cancelled"})

    def test_unknown_dial_outcome_does_not_retry(self):
        self.dial = "bad response"
        self.assertFalse(self.post()["notified"])
        self.assertFalse(self.post()["notified"])
        self.assertEqual([name for name, args in self.calls], ["call_dial"])

    def test_farewell_must_be_explicit_even_after_a_miss_or_during_a_call(self):
        self.post("lookup_catalog", query="网关 M2")
        for phrase in ("谢谢，我还想看另一个", "不需要安装，多少钱", "谢谢", "不留资，继续了解", "我没说再见"):
            self.assertFalse(self.post("end_session", summary=phrase)["ok"], phrase)
        self.assertFalse(self.post("end_session", summary="再见", farewell="不需要安装，多少钱")["ok"])
        ticket = self.ctx.owner_relay.begin(self.sid)
        self.assertIsNotNone(ticket)
        self.assertFalse(self.post("end_session", summary="已经留资，等待店长答复")["ok"])
        self.assertTrue(self.ctx.owner_relay.view()[0])
        self.assertTrue(self.post("end_session", summary="顾客问价后离店", farewell="谢谢，我先走了。")["ok"])
        self.assertFalse(self.ctx.owner_relay.view()[0])

    def test_late_http_quote_drops_audio_card_flash_and_metric(self):
        self.st.add_catalog_item("网关 M200", price="499元/个")
        self.st.add_catalog_item("门窗传感器 T1", price="129元/个")
        flashed = []
        self.ctx.on_catalog_matched = lambda row: flashed.append(row["name"])
        original = web_server.lookup_quote
        for switch in (False, True):
            waiting, release = threading.Event(), threading.Event()
            def slow(st, query):
                quote = original(st, query)
                if "M200" in query:
                    waiting.set()
                    self.assertTrue(release.wait(4))
                return quote
            with patch.object(web_server, "lookup_quote", side_effect=slow), ThreadPoolExecutor(max_workers=1) as pool:
                old = pool.submit(self.post, "lookup_catalog", query="网关 M200")
                try:
                    self.assertTrue(waiting.wait(3))
                    if switch:
                        self.sid += 1
                    new = self.post("lookup_catalog", query="门窗传感器 T1")
                    self.assertTrue(new["quote_verified"])
                finally:
                    release.set()
                answer = old.result(timeout=3)
            self.assertFalse(answer["quote_verified"])
            self.assertEqual(answer["guardrail_flag"], "stale_lookup")
            self.assertNotIn("499", str(answer))
            self.assertEqual(self.ctx.get_last_matched_item()["name"], "门窗传感器 T1")
        self.assertEqual(flashed, ["门窗传感器 T1"] * 2)
        self.assertEqual(self.st.get_product_metrics("2000-01-01", "2100-01-01", "hot"),
                         [{"key": "门窗传感器 T1", "count": 2}])

    def test_duplicate_submission_during_call_reuses_the_same_lead(self):
        waiting, release = threading.Event(), threading.Event()
        def read():
            waiting.set()
            release.wait(4)
            return {"history": [completed(BOT, USER)]}
        self.status = read
        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(self.post)
            try:
                self.assertTrue(waiting.wait(3))
                duplicate = self.post()
            finally:
                release.set()
            result = task.result(timeout=3)
        self.assertEqual(duplicate["lead_id"], result["lead_id"])
        self.assertEqual(duplicate["owner_reply_status"], "busy")
        self.assertEqual(len(self.st.list_recent_leads()), 1)
        self.assertEqual(sum(n == "call_dial" for n, args in self.calls), 1)
        self.assertNotIn(REPLY, str(self.post()))

    def test_concurrent_end_session_discards_inflight_response(self):
        waiting, release = threading.Event(), threading.Event()
        def read():
            waiting.set()
            release.wait(4)
            return {"history":[completed(USER)]}
        self.status = read
        with ThreadPoolExecutor(max_workers=1) as pool:
            wo = pool.submit(self.post)
            try:
                self.assertTrue(waiting.wait(3))
                self.assertTrue(self.ctx.owner_relay.view()[0])
                self.assertEqual(self.post("notify_owner", reason="别重复拨")["owner_reply_status"], "busy")
                self.assertTrue(self.post("end_session", summary="再见")["ok"])
                self.sid += 1
            finally:
                release.set()
            response = wo.result(timeout=3)
        self.assertEqual(response["owner_reply_status"], "cancelled")
        self.assertNotIn(REPLY, str(response))
        self.assertEqual(self.ctx.owner_relay.view(), (False, ""))
        self.assertEqual(sum(n == "call_dial" for n, args in self.calls), 1)
