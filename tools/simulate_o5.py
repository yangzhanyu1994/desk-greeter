#!/usr/bin/env python3
"""DeskGreeter 本机零依赖 O5 全流程模拟验收脚本。

模拟一次完整的 O5 接待工具调用链路，用于无松果 CAM 硬件时进行端到端验收：
1. POST /api/tools/get_shop_info
2. POST /api/tools/lookup_catalog（命中 + 未命中防胡报价提示校验）
3. POST /api/tools/notify_owner（连续触发 2 次，验证 60 秒防刷屏限流）
4. POST /api/tools/save_lead
5. POST /api/tools/end_session
6. 校验 GET /api/state 今日统计与 GET /api/leads/export.csv（UTF-8 BOM）

示例用法：
    python3 tools/simulate_o5.py                       # 自动拉起临时服务并验收
    python3 tools/simulate_o5.py --url http://127.0.0.1:8088
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _http_request(
    base_url: str,
    method: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
    timeout: float = 5.0,
) -> Tuple[int, bytes]:
    url = base_url.rstrip("/") + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json; charset=utf-8"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read()


def run_simulation(base_url: str, is_ephemeral: bool, end_events: Optional[List[str]] = None) -> int:
    results: List[Tuple[str, bool, str]] = []

    def record(name: str, ok: bool, detail: str) -> None:
        results.append((name, ok, detail))
        status_text = "PASS" if ok else "FAIL"
        print(f"[{status_text}] {name}: {detail}")

    # 1. get_shop_info
    st, raw = _http_request(base_url, "POST", "/api/tools/get_shop_info", {})
    try:
        d = json.loads(raw.decode("utf-8"))
        shop = d.get("shop") or {}
        ok = st == 200 and d.get("ok") is True and "shop_name" in shop
        record("get_shop_info", ok, f"HTTP {st}, shop_name={shop.get('shop_name')!r}, open_hours={shop.get('open_hours')!r}")
    except Exception as exc:
        record("get_shop_info", False, f"解析异常: {exc}")

    # 2a. lookup_catalog（命中）
    hit_query = "拿铁"
    if not is_ephemeral:
        _, payload = _http_request(base_url, "GET", "/api/catalog")
        hit_query = next((it["name"] for it in json.loads(payload).get("items", []) if it.get("enabled")), "")
    st, raw = _http_request(base_url, "POST", "/api/tools/lookup_catalog", {"query": hit_query})
    try:
        d = json.loads(raw.decode("utf-8"))
        ok = st == 200 and d.get("ok") is True and d.get("count", 0) >= 1
        if is_ephemeral:
            ok = ok and d.get("quote_verified") is True and "26元" in d.get("quote_text", "")
        record("lookup_catalog(命中)", ok, f"HTTP {st}, query={hit_query!r}, count={d.get('count')}")
    except Exception as exc:
        record("lookup_catalog(命中)", False, f"解析异常: {exc}")

    # 2b. lookup_catalog（未命中防胡报价）
    miss_query = "__不存在的测试商品_XYZ999__"
    st, raw = _http_request(base_url, "POST", "/api/tools/lookup_catalog", {"query": miss_query})
    try:
        d = json.loads(raw.decode("utf-8"))
        note = str(d.get("note") or "")
        ok = st == 200 and d.get("ok") is True and d.get("count") == 0 and d.get("quote_verified") is False and "老板" in note
        record("lookup_catalog(未命中防胡报价)", ok, f"HTTP {st}, count={d.get('count')}, note={note!r}")
    except Exception as exc:
        record("lookup_catalog(未命中防胡报价)", False, f"解析异常: {exc}")

    # 3. notify_owner 连续调用 2 次验证 60s 防刷屏
    notify_payload = {
        "reason": "模拟验收呼叫老板确认报价",
        "urgency": "high",
        "visitor_name": "模拟访客",
        "contact": "13800009999",
    }
    st1, raw1 = _http_request(base_url, "POST", "/api/tools/notify_owner", notify_payload)
    st2, raw2 = _http_request(base_url, "POST", "/api/tools/notify_owner", notify_payload)
    try:
        d1 = json.loads(raw1.decode("utf-8"))
        d2 = json.loads(raw2.decode("utf-8"))
        detail2 = str(d2.get("detail") or "")
        cooldown_hit = (d2.get("ok") is False) and ("限流" in detail2 or "冷却" in detail2 or "频" in detail2 or "60" in detail2 or "cooldown" in detail2.lower())
        if is_ephemeral:
            ok = st1 == 200 and st2 == 200 and d1.get("ok") is True and cooldown_hit
        else:
            # 外部服务可能未配置真实 Webhook，但必须返回合法 JSON
            ok = st1 == 200 and st2 == 200 and ("ok" in d1) and ("ok" in d2)
        record(
            "notify_owner(含60s防刷屏)",
            ok,
            f"第1次 ok={d1.get('ok')} ({d1.get('detail')}); 第2次 ok={d2.get('ok')} ({detail2})",
        )
    except Exception as exc:
        record("notify_owner(含60s防刷屏)", False, f"解析异常: {exc}")

    # 4. save_lead
    st, raw = _http_request(
        base_url,
        "POST",
        "/api/tools/save_lead",
        {
            "visitor_name": "王模拟",
            "contact": "13911112222",
            "intent": "咨询团购与定制价格",
            "urgency": "normal",
        },
    )
    try:
        d = json.loads(raw.decode("utf-8"))
        ok = st == 200 and d.get("ok") is True and int(d.get("lead_id") or 0) > 0
        record("save_lead", ok, f"HTTP {st}, lead_id={d.get('lead_id')}, notified={d.get('notified')}")
    except Exception as exc:
        record("save_lead", False, f"解析异常: {exc}")

    # 5. end_session
    summary = "模拟验收完成，已记录访客留资"
    st, raw = _http_request(base_url, "POST", "/api/tools/end_session", {"summary": summary})
    try:
        d = json.loads(raw.decode("utf-8"))
        cb_ok = True if end_events is None else (summary in end_events)
        ok = st == 200 and d.get("ok") is True and cb_ok
        record("end_session", ok, f"HTTP {st}, callback_received={cb_ok}, msg={d.get('message')!r}")
    except Exception as exc:
        record("end_session", False, f"解析异常: {exc}")

    # 6. /api/state 今日统计
    st, raw = _http_request(base_url, "GET", "/api/state")
    try:
        d = json.loads(raw.decode("utf-8"))
        stats = d.get("stats") or {}
        leads_cnt = int(stats.get("leads_count", stats.get("leads_today", 0)))
        ok = st == 200 and d.get("ok") is True and leads_cnt >= 1
        record("api_state(今日统计)", ok, f"HTTP {st}, leads_count={leads_cnt}, catalog_enabled={stats.get('catalog_enabled')}")
    except Exception as exc:
        record("api_state(今日统计)", False, f"解析异常: {exc}")

    # 7. /api/leads/export.csv（UTF-8 BOM）
    st, raw = _http_request(base_url, "GET", "/api/leads/export.csv")
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    has_lead = "王模拟".encode("utf-8") in raw
    ok = st == 200 and has_bom and has_lead
    record("leads_export_csv(UTF-8 BOM)", ok, f"HTTP {st}, has_bom={has_bom}, bytes={len(raw)}")

    passed = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    print(f"\n模拟验收汇总：{passed}/{total} 项通过")
    return 0 if passed == total else 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="DeskGreeter 本机 O5 全流程模拟验收脚本")
    parser.add_argument(
        "--url",
        default="",
        help="目标服务地址（例如 http://127.0.0.1:8088）；留空则自动拉起临时 ThreadingHTTPServer",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.url.strip():
        print(f"连接目标服务：{args.url.strip()}")
        return run_simulation(args.url.strip(), is_ephemeral=False)

    # 自动拉起临时服务进行自包含验收
    from greeter import o5_config_gen, presets
    from greeter.notifier import Notifier
    from greeter.storage import GreeterStorage
    from greeter.web_server import WebAppContext, create_web_server

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        store = GreeterStorage(td_path / "sim.db")
        presets.apply_preset(store, "cafe", replace_catalog=True)
        store.update_settings(
            {
                "shop_name": "模拟验收咖啡馆",
                "shop_status": "营业中",
                "open_hours": "09:00-21:00",
                "notify_channel": "feishu",
                "feishu_webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/sim-token-0000",
            }
        )

        def mock_http_sender(_url: str, _payload: Dict[str, Any], _timeout: float) -> Tuple[int, str]:
            return 200, json.dumps({"code": 0, "errcode": 0})

        notifier = Notifier(http_sender=mock_http_sender)
        end_events: List[str] = []

        def sync_fn(settings: Dict[str, Any]) -> Dict[str, Any]:
            return o5_config_gen.safe_sync(
                active=False,
                settings=settings,
                target_path=td_path / "o5_config.json",
                storage=store,
            )

        ctx = WebAppContext(
            storage=store,
            notifier=notifier,
            presets_module=presets,
            config_sync_fn=sync_fn,
            on_end_session=lambda s: end_events.append(s),
            data_dir=td_path,
        )
        server = create_web_server(ctx, host="127.0.0.1", port=0)
        server.start_background()
        base_url = f"http://127.0.0.1:{server.bound_port}"
        print(f"已启动临时验收服务：{base_url}")
        try:
            return run_simulation(base_url, is_ephemeral=True, end_events=end_events)
        finally:
            server.shutdown()
            store.close()


if __name__ == "__main__":
    raise SystemExit(main())
