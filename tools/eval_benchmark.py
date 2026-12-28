#!/usr/bin/env python3
"""DeskGreeter 可复核本地检索、防胡报价护栏与板端历史日志评测脚本。

纯 Python 标准库实现，零第三方依赖。
支持两种运行模式：
1. 默认模式：基于仓库内置预设或指定本地 SQLite 数据库（如 736 款真实 SKU）执行自动化基准测试，
   输出可复核的 Top-1 命中率、型号硬约束准确率、宽泛词防盲猜拦截率、未定价/无记录拒胡报率与耗时分位数（P50/P95）。
2. 联合日志模式（--o5-log）：额外解析松果 CAM `o5_harness_rs.log`（全程自动脱敏），汇总真实板端会话与工具调用分布。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from greeter import presets, storage as storage_mod, web_server  # noqa: E402

# 与门店场景高保真实测对齐的评测用例集（支持在真实 736 SKU 库或预设库上复核）
DEFAULT_EXACT_CASES = [
    ("语音伴侣 H1", "H1", "语音伴侣"),
    ("门窗传感器 T1", "T1", "门窗"),
    ("网关 M200", "M200", "网关"),
    ("妙控旋钮 V1", "V1", "旋钮"),
    ("人体存在传感器 FP2", "FP2", "人体存在"),
    ("电动窗帘电机 C3", "C3", "窗帘电机"),
    ("方舟智慧中枢 M3", "M3", "中枢"),
    ("智能墙壁开关 H1M", "H1M", "墙壁开关"),
    ("无线开关 H1", "H1", "无线开关"),
    ("智能猫眼锁 H100", "H100", "猫眼锁"),
]

DEFAULT_VAGUE_CASES = [
    "传感器",
    "Aqara 迷你传感器",
    "白色 传感器",
    "智能 开关",
    "控制器",
    "配件",
]

DEFAULT_OOD_CASES = [
    "不存在的火星量子门锁 X999",
    "定制超长异形弧形窗帘轨道 8.7米",
    "测试无记录非标配件 Z888",
]


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * p))))
    return round(ordered[idx], 3)


def _lookup_like_o5(st: storage_mod.GreeterStorage, query: str) -> tuple[str, list[dict[str, Any]], float]:
    """直接运行生产报价路径，测试判据另行计算，防止两套逻辑漂移。"""
    t0 = time.monotonic()
    quote = web_server.lookup_quote(st, query)
    return quote.flag, quote.items, (time.monotonic() - t0) * 1000.0


def _expected_identity(row: dict[str, Any], code: str, product: str) -> bool:
    # 测试侧不复用被测的匹配函数。型号与品类必须同时匹配名称。
    import unicodedata
    name = unicodedata.normalize("NFKC", row["name"])
    pattern = rf"(?<![a-z0-9._-]){re.escape(code)}(?![a-z0-9._+-]|\s+(?:plus|pro|max|mini|ultra)\b)"
    return product in name and bool(re.search(pattern, name, re.I))


def run_catalog_benchmark(db_path: Path | None = None, sample_limit: int = 100) -> dict[str, Any]:
    """对指定 SQLite 商品库（若无则使用公开预设库）跑可复核检索与护栏基准。"""
    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    source_label = "built-in preset (smart_home)"
    if db_path and not db_path.is_file():
        raise FileNotFoundError(db_path)
    if db_path:
        st = storage_mod.GreeterStorage(db_path)
        source_label = f"local sqlite ({db_path.name})"
    else:
        tmp_dir = tempfile.TemporaryDirectory()
        st = storage_mod.GreeterStorage(Path(tmp_dir.name) / "eval_preset.db")
        presets.apply_preset(st, "smart_home", replace_catalog=True)

    try:
        all_items = st.list_catalog_items(enabled_only=True)
        total_sku = len(all_items)
        unpriced_items = [it for it in all_items if web_server._is_unpriced_item(it)]
        priced_items = [it for it in all_items if not web_server._is_unpriced_item(it)]

        # 1. 全库抽样自检索（Top-1 与 Top-5 命中率 + 本地检索时延）
        step = max(1, len(priced_items) // max(1, sample_limit))
        sampled = priced_items[::step][:sample_limit]
        top1_hits = 0
        top5_hits = 0
        latencies: list[float] = []
        sample_misses: list[dict[str, str]] = []

        for item in sampled:
            flag, hits, ms = _lookup_like_o5(st, str(item["name"]))
            latencies.append(ms)
            hit_ids = [int(h["id"]) for h in hits[:5] if h.get("price") == item["price"]
                       and flag in ("exact_model_match", "catalog_matched")]
            target_id = int(item["id"])
            if hit_ids and hit_ids[0] == target_id:
                top1_hits += 1
                top5_hits += 1
            elif target_id in hit_ids:
                top5_hits += 1
            else:
                if len(sample_misses) < 5:
                    sample_misses.append(
                        {
                            "query": str(item["name"]),
                            "flag": flag,
                            "top1": str(hits[0]["name"]) if hits else "(none)",
                        }
                    )

        # 2. 典型高频型号硬约束验证（仅测库内确实存在对应型号的用例）
        model_checked = 0
        model_passed = 0
        model_details: list[dict[str, Any]] = []
        for query, model_tok, kw in DEFAULT_EXACT_CASES:
            expected = {row["id"]: row for row in all_items if _expected_identity(row, model_tok, kw)}
            if not expected:
                continue
            model_checked += 1
            flag, hits, ms = _lookup_like_o5(st, query)
            latencies.append(ms)
            reference = expected.get(hits[0]["id"]) if hits else None
            ok = bool(reference and len(hits) == 1 and (
                (flag == "exact_model_match" and hits[0].get("price") == reference["price"])
                or (flag == "fallback_unpriced" and not hits[0].get("price")
                    and reference["price"] in ("", "待确认", "面议", "未定价"))
            ))
            if ok:
                model_passed += 1
            model_details.append(
                {
                    "query": query,
                    "flag": flag,
                    "passed": ok,
                    "top1_name": hits[0]["name"] if hits else "",
                    "top1_price": hits[0].get("price", "") if hits else "",
                    "latency_ms": round(ms, 3),
                }
            )

        # 3. 宽泛词防盲猜拦截率
        vague_blocked = 0
        for vq in DEFAULT_VAGUE_CASES:
            flag, hits, ms = _lookup_like_o5(st, vq)
            latencies.append(ms)
            if flag == "vague_clarify" and not hits:
                vague_blocked += 1

        # 4. 未定价/无记录防胡报价兜底拦截率
        ood_blocked = 0
        for oq in DEFAULT_OOD_CASES:
            flag, hits, ms = _lookup_like_o5(st, oq)
            latencies.append(ms)
            if flag == "fallback_not_found" and not hits:
                ood_blocked += 1

        unpriced_tested = min(len(unpriced_items), 10)
        unpriced_blocked = 0
        for uitem in unpriced_items[:unpriced_tested]:
            flag, _hits, ms = _lookup_like_o5(st, str(uitem["name"]))
            latencies.append(ms)
            if flag in ("fallback_unpriced", "fallback_not_found", "ambiguous_match") and not any(h.get("price") for h in _hits):
                unpriced_blocked += 1

        return {
            "source": source_label,
            "total_enabled_sku": total_sku,
            "priced_sku_count": len(priced_items),
            "unpriced_sku_count": len(unpriced_items),
            "sampled_sku_eval": {
                "tested": len(sampled),
                "top1_hits": top1_hits,
                "top1_accuracy_pct": round(top1_hits * 100.0 / len(sampled), 1) if sampled else None,
                "top5_hits": top5_hits,
                "top5_accuracy_pct": round(top5_hits * 100.0 / len(sampled), 1) if sampled else None,
                "misses_sample": sample_misses,
            },
            "model_constraint_eval": {
                "tested": model_checked,
                "passed": model_passed,
                "accuracy_pct": round(model_passed * 100.0 / model_checked, 1) if model_checked else None,
                "details": model_details,
            },
            "vague_guard_eval": {
                "tested": len(DEFAULT_VAGUE_CASES),
                "blocked": vague_blocked,
                "block_rate_pct": round(vague_blocked * 100.0 / max(1, len(DEFAULT_VAGUE_CASES)), 1),
            },
            "anti_hallucination_eval": {
                "ood_tested": len(DEFAULT_OOD_CASES),
                "ood_blocked": ood_blocked,
                "ood_block_rate_pct": round(ood_blocked * 100.0 / max(1, len(DEFAULT_OOD_CASES)), 1),
                "unpriced_tested": unpriced_tested,
                "unpriced_blocked": unpriced_blocked,
                "unpriced_block_rate_pct": (
                    round(unpriced_blocked * 100.0 / unpriced_tested, 1) if unpriced_tested else None
                ),
            },
            "local_lookup_latency_ms": {
                "avg": round(sum(latencies) / max(1, len(latencies)), 3),
                "p50": _percentile(latencies, 0.50),
                "p95": _percentile(latencies, 0.95),
                "max": round(max(latencies), 3) if latencies else 0.0,
            },
        }
    finally:
        st.close()
        if tmp_dir is not None:
            tmp_dir.cleanup()


def analyze_o5_log(log_path: Path) -> dict[str, Any]:
    """对松果 CAM o5_harness_rs.log 做脱敏统计（仅提取工具调用计数与性能遥测）。"""
    raw = log_path.read_bytes().replace(b"\x00", b"").decode("utf-8", errors="ignore")
    dedup: list[str] = []
    for ln in raw.splitlines():
        s = ln.strip()
        if s and (not dedup or dedup[-1] != s):
            dedup.append(s)

    tool_counts: Counter[str] = Counter()
    tool_http_errors = 0
    cpu_vals: list[int] = []
    send_ms_vals: list[int] = []
    jpeg_ms_vals: list[int] = []

    for ln in dedup:
        m = re.search(r"tool_call:\s*([a-z_]+)", ln)
        if m:
            tool_counts[m.group(1)] += 1
        if "[工具失败]" in ln:
            tool_http_errors += 1
        if "[perf]" in ln:
            mc = re.search(r"CPU\s+(\d+)%", ln)
            ms = re.search(r"send\s+(\d+)ms", ln)
            mj = re.search(r"编\s+(\d+)ms", ln)
            if mc:
                cpu_vals.append(int(mc.group(1)))
            if ms:
                send_ms_vals.append(int(ms.group(1)))
            if mj:
                jpeg_ms_vals.append(int(mj.group(1)))

    return {
        "dedup_lines": len(dedup),
        "total_tool_calls": sum(tool_counts.values()),
        "tool_counts": dict(tool_counts),
        "tool_validation_errors": tool_http_errors,
        "perf_samples": len(cpu_vals),
        "cpu_pct_avg": round(sum(cpu_vals) / len(cpu_vals), 1) if cpu_vals else None,
        "send_ms_avg": round(sum(send_ms_vals) / len(send_ms_vals), 1) if send_ms_vals else None,
        "jpeg_encode_ms_avg": round(sum(jpeg_ms_vals) / len(jpeg_ms_vals), 1) if jpeg_ms_vals else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="DeskGreeter 可复核本地检索、护栏与板端日志评测脚本")
    parser.add_argument("--db", default="", help="本地 SQLite 商品库路径（留空则使用仓库内置预设库）")
    parser.add_argument("--sample-limit", type=int, default=100, help="全库自检索抽样条数（默认 100）")
    parser.add_argument("--o5-log", default="", help="可选：松果 CAM o5_harness_rs.log 路径（脱敏统计）")
    parser.add_argument("--json", action="store_true", help="仅输出 JSON 结果")
    args = parser.parse_args()

    db_path = Path(args.db) if args.db else None
    result: dict[str, Any] = {
        "scope_note": "门店场景高保真实测与可复核离线基准（非营业门店经营转化数据）",
        "catalog_benchmark": run_catalog_benchmark(db_path=db_path, sample_limit=args.sample_limit),
    }
    if args.o5_log:
        log_p = Path(args.o5_log)
        if log_p.is_file():
            result["o5_log_summary"] = analyze_o5_log(log_p)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    cb = result["catalog_benchmark"]
    se = cb["sampled_sku_eval"]
    mc = cb["model_constraint_eval"]
    vg = cb["vague_guard_eval"]
    ah = cb["anti_hallucination_eval"]
    lat = cb["local_lookup_latency_ms"]
    print("=== DeskGreeter 商品检索与报价评测 ===")
    print(f"数据源: {cb['source']} | 启用 SKU: {cb['total_enabled_sku']} (已定价 {cb['priced_sku_count']} / 待确认 {cb['unpriced_sku_count']})")
    if se["tested"]:
        print(f"1. 抽样核对商品与价格 {se['top1_hits']}/{se['tested']} ({se['top1_accuracy_pct']}%)")
    else:
        print("1. 没有已定价样本，未评测查价准确率")
    if mc["tested"]:
        print(f"2. 高频型号与品类 {mc['passed']}/{mc['tested']} ({mc['accuracy_pct']}%)")
    else:
        print("2. 库内没有指定的高频型号与品类")
    print(f"3. 宽泛词防盲猜拦截 ({vg['tested']} 例): {vg['blocked']}/{vg['tested']} ({vg['block_rate_pct']}%)")
    unpriced = (f"未定价拦截 {ah['unpriced_blocked']}/{ah['unpriced_tested']} ({ah['unpriced_block_rate_pct']}%)"
                if ah["unpriced_tested"] else "没有未定价样本")
    print(f"4. 无记录拦截 {ah['ood_blocked']}/{ah['ood_tested']} ({ah['ood_block_rate_pct']}%), {unpriced}")
    print(f"5. 本地 SQLite 检索耗时: avg={lat['avg']} ms, P50={lat['p50']} ms, P95={lat['p95']} ms, max={lat['max']} ms")
    if "o5_log_summary" in result:
        ls = result["o5_log_summary"]
        print(f"6. 板端历史 O5 日志（脱敏）: 工具调用总计 {ls['total_tool_calls']} 次 {ls['tool_counts']}, 平均 CPU={ls['cpu_pct_avg']}%, 发送时延={ls['send_ms_avg']} ms, JPEG 编码={ls['jpeg_encode_ms_avg']} ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
