#!/usr/bin/env python3
"""DeskGreeter 产品知识库离线批量导入工具（纯 Python 标准库，零第三方依赖）。

支持将导出自 Notion/表格的 JSON 产品清单批量清洗入库 SQLite，
并可选并发下载与压缩离线缩略图（macOS 自动调用 sips 缩放至最长边 256px JPEG），
图片路径统一以便携相对路径 `catalog_images/item_<id>.<ext>` 写入数据库，
确保电脑端打包的 `data/greeter.db` 拷贝到松果 CAM 后开箱即用。

安全红线：
- 显式丢弃任何 `成本价` / `cost` / `cost_price` 等敏感进货成本字段，绝不写入数据库或日志。
- 无有效正数销售价的条目一律标记为 `待确认`，严守防胡报价红线。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from greeter import presets
from greeter.storage import GreeterStorage

# 敏感成本字段黑名单（大小写不敏感匹配后一律丢弃）
FORBIDDEN_COST_KEYS = frozenset(
    {
        "成本价",
        "成本",
        "进货价",
        "底价",
        "采购价",
        "批发价",
        "cost",
        "cost_price",
        "purchase_price",
        "wholesale_price",
    }
)

_MODEL_TOKEN_RE = re.compile(r"\b[A-Za-z]{1,6}\d+[A-Za-z0-9\-]*\b")
_HTML_BR_RE = re.compile(r"<br\s*/?>", flags=re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def strip_forbidden_fields(record: Dict[str, Any]) -> Dict[str, Any]:
    """显式移除任何敏感成本价/进货价字段。"""
    cleaned: Dict[str, Any] = {}
    for k, v in record.items():
        key_str = str(k).strip()
        if key_str in FORBIDDEN_COST_KEYS or key_str.lower() in FORBIDDEN_COST_KEYS:
            continue
        cleaned[key_str] = v
    return cleaned


def clean_html_text(raw: Any) -> str:
    """将 <br /> 等 HTML 标签清洗为简洁中文分隔文本。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    text = _HTML_BR_RE.sub("；", text)
    text = _HTML_TAG_RE.sub("", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n+", "；", text)
    text = re.sub(r"(?:；\s*){2,}", "；", text)
    return text.strip(" ；,，")


def extract_model_tokens(name: str) -> List[str]:
    """从商品名称中提取型号关键词（如 D200i、FP2、H1、E1、T1、M3）。"""
    seen = set()
    tokens: List[str] = []
    for match in _MODEL_TOKEN_RE.findall(name or ""):
        tok = match.strip()
        low = tok.lower()
        if tok and low not in seen:
            seen.add(low)
            tokens.append(tok)
    return tokens


def format_sale_price(raw_price: Any, unit: str = "") -> str:
    """将销售价格式化为简洁标价；缺失或非正数一律返回 '待确认'。"""
    if raw_price is None or raw_price == "" or isinstance(raw_price, bool):
        return "待确认"
    val: Optional[float] = None
    if isinstance(raw_price, (int, float)):
        val = float(raw_price)
    else:
        s = str(raw_price).strip().replace("¥", "").replace("￥", "").replace("元", "").replace(",", "")
        m = re.search(r"^\d+(?:\.\d+)?$", s)
        if m:
            val = float(s)
    if val is None or val <= 0:
        return "待确认"
    if abs(val - round(val)) < 1e-6:
        num_text = str(int(round(val)))
    else:
        num_text = f"{val:.2f}".rstrip("0").rstrip(".")
    clean_unit = str(unit or "").strip().lstrip("/")
    if clean_unit:
        return f"{num_text}元/{clean_unit}"
    return f"{num_text}元"


def normalize_product_record(raw_record: Dict[str, Any]) -> Optional[Tuple[Dict[str, Any], str]]:
    """清洗单条原始产品记录，返回 (catalog_item_dict, image_url)。"""
    if not isinstance(raw_record, dict):
        return None
    rec = strip_forbidden_fields(raw_record)

    name = str(
        rec.get("name")
        or rec.get("商品名称")
        or rec.get("产品名称")
        or rec.get("title")
        or ""
    ).strip()
    name = re.sub(r"\s+", " ", name)
    if not name:
        return None

    spec = clean_html_text(rec.get("spec") or rec.get("规格") or "")
    category = str(
        rec.get("category")
        or rec.get("类别")
        or rec.get("分类")
        or "通用"
    ).strip() or "通用"
    unit = str(rec.get("unit") or rec.get("单位") or "").strip()

    raw_sale_price = rec.get("sale_price")
    if raw_sale_price is None:
        raw_sale_price = rec.get("price")
    if raw_sale_price is None:
        raw_sale_price = rec.get("销售价")
    price = format_sale_price(raw_sale_price, unit=unit)
    stock_status = "在售" if price != "待确认" else "待确认"

    # 融合 spec 与型号关键词到 aliases，提升口语/型号查价命中率
    alias_parts: List[str] = []
    seen_alias = set()
    raw_aliases = rec.get("aliases") or rec.get("别名") or ""
    if isinstance(raw_aliases, list):
        candidates = [str(x).strip() for x in raw_aliases]
    else:
        candidates = re.split(r"[,，;；/]+", str(raw_aliases))
    if spec:
        candidates.append(spec)
    candidates.extend(extract_model_tokens(name))
    for cand in candidates:
        c = cand.strip()
        if not c:
            continue
        low = c.lower()
        if low in seen_alias:
            continue
        seen_alias.add(low)
        alias_parts.append(c)
    aliases = ",".join(alias_parts)[:240]

    desc_parts: List[str] = []
    if spec:
        desc_parts.append(f"规格：{spec}")
    raw_desc = (
        rec.get("highlights")
        or rec.get("description")
        or rec.get("feature")
        or rec.get("features")
        or rec.get("功能介绍")
        or rec.get("简介")
        or rec.get("备注")
        or ""
    )
    cleaned_desc = clean_html_text(raw_desc)
    if cleaned_desc:
        desc_parts.append(cleaned_desc)
    highlights = "；".join(desc_parts)[:400]

    image_url = str(
        rec.get("image_url")
        or rec.get("图片")
        or rec.get("image")
        or ""
    ).strip()

    item_dict = {
        "name": name[:120],
        "aliases": aliases,
        "category": category[:60],
        "price": price,
        "stock_status": stock_status,
        "highlights": highlights,
        "enabled": True,
        "image_path": "",
    }
    return item_dict, image_url


def _detect_image_ext(data: bytes) -> Optional[str]:
    """根据图片魔数推断文件扩展名。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    return None


def _atomic_write_bytes(target_path: Path, data: bytes) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(target_path.suffix + ".tmp")
    with open(tmp_path, "wb") as fp:
        fp.write(data)
        fp.flush()
        os.fsync(fp.fileno())
    os.replace(tmp_path, target_path)


def _download_bytes(url: str, timeout: int = 15) -> bytes:
    """下载图片字节（仅允许 http/https，超时 15s，失败重试 1 次）。"""
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError("仅支持 http/https 图片链接")
    last_exc: Optional[Exception] = None
    for _ in range(2):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "DeskGreeter-CatalogImporter/1.0"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read(12 * 1024 * 1024)
            if not data:
                raise ValueError("下载结果为空")
            return data
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


def _download_and_save_image(
    item_id: int,
    url: str,
    images_dir: Path,
    max_edge: int,
    has_sips: bool,
) -> Tuple[str, str]:
    """下载单张商品图并可选用 macOS sips 缩放为 JPEG。

    返回 (status, relative_image_path)，status 为 'downloaded' | 'skipped' | 'failed'。
    """
    # 断点续传：若已存在同名任意扩展名非空文件，直接跳过下载
    for ext in ("jpg", "jpeg", "png", "webp", "gif"):
        existing = images_dir / f"item_{item_id}.{ext}"
        if existing.is_file() and existing.stat().st_size > 0:
            return "skipped", f"catalog_images/{existing.name}"

    try:
        raw_bytes = _download_bytes(url, timeout=15)
        detected_ext = _detect_image_ext(raw_bytes)
        if detected_ext is None:
            return "failed", ""

        if has_sips and max_edge > 0:
            out_name = f"item_{item_id}.jpg"
            out_path = images_dir / out_name
            with tempfile.TemporaryDirectory() as td:
                src_path = Path(td) / f"src.{detected_ext}"
                dst_path = Path(td) / "out.jpg"
                src_path.write_bytes(raw_bytes)
                proc = subprocess.run(
                    [
                        "sips",
                        "-Z",
                        str(max_edge),
                        "-s",
                        "format",
                        "jpeg",
                        "-s",
                        "formatOptions",
                        "82",
                        str(src_path),
                        "--out",
                        str(dst_path),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=20,
                    check=False,
                )
                if proc.returncode == 0 and dst_path.is_file() and dst_path.stat().st_size > 0:
                    _atomic_write_bytes(out_path, dst_path.read_bytes())
                    return "downloaded", f"catalog_images/{out_name}"

        # 无 sips 或转换失败时，按原始魔数格式保存
        out_name = f"item_{item_id}.{detected_ext}"
        out_path = images_dir / out_name
        _atomic_write_bytes(out_path, raw_bytes)
        return "downloaded", f"catalog_images/{out_name}"
    except Exception:
        return "failed", ""


def _load_records(input_path: Path) -> List[Dict[str, Any]]:
    raw = json.loads(input_path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)]
    if isinstance(raw, dict):
        for key in ("items", "products", "records", "data", "results"):
            if isinstance(raw.get(key), list):
                return [x for x in raw[key] if isinstance(x, dict)]
    raise ValueError("输入 JSON 必须是数组或包含 items/products/records 数组的对象")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="DeskGreeter 产品知识库离线批量导入工具")
    parser.add_argument("--input", required=True, help="输入 JSON 产品清单路径")
    parser.add_argument("--db", default="data/greeter.db", help="目标 SQLite 数据库路径（默认 data/greeter.db）")
    parser.add_argument("--images-dir", default="", help="离线图片目录（默认 <db同级>/catalog_images）")
    parser.add_argument("--download-images", action="store_true", help="并发下载并压缩离线缩略图")
    parser.add_argument("--max-edge", type=int, default=256, help="缩略图最长边像素（默认 256）")
    parser.add_argument("--workers", type=int, default=8, help="图片下载并发线程数（默认 8）")
    parser.add_argument(
        "--apply-smart-home-preset",
        action="store_true",
        help="若库内未设置店名，自动初始化 smart_home 门店基础设置（不覆盖已导入商品）",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    input_path = Path(args.input).resolve()
    if not input_path.is_file():
        print(f"[错误] 输入文件不存在：{input_path}")
        return 1

    db_path = Path(args.db).resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    images_dir = Path(args.images_dir).resolve() if args.images_dir else (db_path.parent / "catalog_images")
    images_dir.mkdir(parents=True, exist_ok=True)

    try:
        raw_records = _load_records(input_path)
    except Exception as exc:
        print(f"[错误] 读取输入 JSON 失败：{exc}")
        return 1

    store = GreeterStorage(db_path)
    try:
        if args.apply_smart_home_preset:
            current_name = str(store.get_setting("shop_name", "") or "").strip()
            if not current_name:
                presets.apply_preset(store, "smart_home", replace_catalog=False)
                print("[信息] 已初始化 smart_home 门店基础设置（保留导入商品）")

        imported_count = 0
        pending_price_count = 0
        skipped_invalid = 0
        download_tasks: List[Tuple[int, str]] = []

        for raw_rec in raw_records:
            normalized = normalize_product_record(raw_rec)
            if normalized is None:
                skipped_invalid += 1
                continue
            item_dict, image_url = normalized
            saved = store.add_catalog_item(
                name=item_dict["name"],
                aliases=item_dict["aliases"],
                category=item_dict["category"],
                price=item_dict["price"],
                stock_status=item_dict["stock_status"],
                highlights=item_dict["highlights"],
                enabled=True,
                image_path="",
            )
            item_id = int(saved["id"])
            imported_count += 1
            if item_dict["price"] == "待确认":
                pending_price_count += 1
            if args.download_images and image_url:
                download_tasks.append((item_id, image_url))

        img_downloaded = 0
        img_skipped = 0
        img_failed = 0
        if args.download_images and download_tasks:
            has_sips = shutil.which("sips") is not None
            workers = max(1, min(int(args.workers), 16))
            print(
                f"[信息] 开始下载 {len(download_tasks)} 张商品图片"
                f"（并发={workers}, max_edge={args.max_edge}, sips={'启用' if has_sips else '不可用'}）..."
            )
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {
                    pool.submit(
                        _download_and_save_image,
                        item_id,
                        url,
                        images_dir,
                        max(32, int(args.max_edge)),
                        has_sips,
                    ): item_id
                    for item_id, url in download_tasks
                }
                for fut in concurrent.futures.as_completed(future_map):
                    item_id = future_map[fut]
                    status, rel_path = fut.result()
                    if status == "downloaded":
                        img_downloaded += 1
                        store.update_catalog_item(item_id, image_path=rel_path)
                    elif status == "skipped":
                        img_skipped += 1
                        store.update_catalog_item(item_id, image_path=rel_path)
                    else:
                        img_failed += 1

        total_bytes = sum(
            p.stat().st_size for p in images_dir.iterdir() if p.is_file()
        )
        total_mb = total_bytes / (1024 * 1024)

        print("\n=== 导入完成汇总 ===")
        print(f"数据库路径：{db_path}")
        print(f"图片目录：{images_dir}")
        print(f"成功导入商品：{imported_count} 条（跳过无效：{skipped_invalid} 条）")
        print(f"无明确销售价（已标待确认）：{pending_price_count} 条")
        if args.download_images:
            print(f"图片结果：成功下载 {img_downloaded} 张，跳过已存在 {img_skipped} 张，失败 {img_failed} 张")
        print(f"图片目录总大小：{total_mb:.2f} MB")
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
