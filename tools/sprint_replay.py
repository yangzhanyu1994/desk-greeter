"""离线重复演练，库存与期望答案由固定规则独立构造，不接入门店或外部服务。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from greeter.aqara_mcp import build_daily_review
from greeter.storage import GreeterStorage
from greeter.web_server import lookup_quote


def replay() -> dict:
    errors = []
    cases = {"priced": 0, "blocked": 0, "reports": 0}

    def check(group, label, passed):
        cases[group] += 1
        if not passed:
            errors.append(label)

    with GreeterStorage(":memory:") as st:
        for i in range(1, 739):
            st.add_catalog_item(f"测试设备 Z{i}", price=f"{1000+i}元/个")
        for i in range(1, 739):
            quote = lookup_quote(st, f"测试设备 Z{i}")
            check("priced", f"Z{i}", quote.verified
                  and quote.item["name"] == f"测试设备 Z{i}"
                  and quote.item["price"] == f"{1000+i}元/个")

        # 固定答案的反例。只拒答也会在上面的成功组和下方配件组失败。
        for host, model, suffix in (("语音伴侣", "H1", "底座"), ("网关", "M200", "支架"),
                                    ("窗帘电机", "C200", "传动箱")):
            title = host + model + suffix
            st.add_catalog_item(title, category="配件", price="38元/个")
            for question in (model, host + model, host + " " + model + "多少钱"):
                answer = lookup_quote(st, question)
                check("blocked", question, not answer.verified and "38元" not in str(answer))
            part = lookup_quote(st, title)
            check("priced", title, part.verified and part.item["price"] == "38元/个"
                  and part.item["name"] == title)

        st.add_catalog_item("智能墙壁开关 H1M", price="177元/个")
        for question in ("墙壁开关 H1", "网关 M2", "网关 M200 Pro", "Z1 和 Z12", "Z739", "这个多少钱"):
            answer = lookup_quote(st, question)
            check("blocked", question, not answer.verified and not any("price" in i for i in answer.items))

        day = "2026-12-29"
        first = st.create_session(started_at=day + "T10:00:00")["id"]
        st.create_session(started_at=day + "T11:00:00")
        for i in range(105):
            st.add_lead(session_id=first, created_at=day + "T10:01:00", notified=i >= 5)
        result = build_daily_review(st, day)
        for key, expected in (("leads_count", 105), ("pending_leads_count", 5),
                              ("converted_sessions", 1), ("conversion_rate", 50.0)):
            check("reports", key, result[key] == expected)
    return {"source": "synthetic_offline", "checks": cases, "total": sum(cases.values()),
            "failures": errors, "passed": not errors}


if __name__ == "__main__":
    report = replay()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    sys.exit(0 if report["passed"] else 1)
