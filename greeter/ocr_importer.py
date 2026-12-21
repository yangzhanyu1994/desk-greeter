"""价目表与菜单图片 OCR 导入模块（纯 Python 标准库，零第三方依赖）。

支持调用兼容 OpenAI chat/completions 协议的 MAP API（如 MiniCPM-V-4.7-35B-A3B /
MiniCPM-V-4.7-1B / MiniCPM-OCR-1.0），并内置可独立单测的 JSON 围栏/导语剥离解析器，将识别结果
规范化为结构化商品列表：
    [{name, aliases, category, price, stock_status, highlights}]

安全说明：
- API Key 仅从参数或环境变量 MODELBEST_API_KEY 读取，绝不在日志或错误信息中泄露。
- 严格校验 base64 数据与返回值结构。
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_MAP_BASE_URL = "https://api.modelbest.cn/v1"
DEFAULT_OCR_MODEL = "MiniCPM-V-4.7-35B-A3B"
DEFAULT_TIMEOUT_SEC = 45
MAX_IMAGE_BYTES = 8 * 1024 * 1024  # 8 MB 原始图片上限

ALLOWED_STOCK_STATUSES = ("在售", "售罄", "紧张", "待确认")

SYSTEM_PROMPT = (
    "你是门店价目表与菜单结构化识别助手。"
    "请仔细读取图片中的所有商品、饮品、服务项目及其价格与说明，"
    "仅输出严格的 JSON 数组，不要添加任何解释性文字或 Markdown 说明。"
    "每个元素必须包含以下字段：\n"
    "- name: 字符串，商品名称（必填）\n"
    "- aliases: 字符串，常见简称或别名，多个用逗号分隔，没有则填空字符串\n"
    "- category: 字符串，分类，如 咖啡/茶饮/套餐/服务/零售，无法判断则填 通用\n"
    "- price: 字符串，标价（保留原币种或单位，如 28元 / ¥35 / 待确认），"
    "若图片未写明价格请填 待确认，严禁猜测或编造\n"
    "- stock_status: 字符串，只能是 在售、售罄、紧张、待确认 之一\n"
    "- highlights: 字符串，规格、卖点或备注，没有则填空字符串"
)

PRODUCT_VISION_PROMPT = (
    "你是门店单件商品快速建档视觉助手。"
    "请观察图片中主体商品的外观特征（品类、颜色、形状、材质、包装细节、明显标识），"
    "并结合店主提供的口语备注，仅输出一个严格的 JSON 对象，不要添加任何解释文字或 Markdown。"
    "对象必须包含以下字段：\n"
    "- name: 字符串，简洁准确的商品名称（必填）\n"
    "- aliases: 字符串，供客人举物或口语查询命中的外观关键词与常见简称，多个用逗号分隔"
    "（例如：白色陶瓷杯,马克杯,手柄杯）\n"
    "- category: 字符串，商品分类，如 饮品/零食/日用百货/数码配件/文创礼品/服务，无法判断则填 通用\n"
    "- price: 字符串，标价（如 10元 / 22.5元）；若口语备注和图片均未说明价格请填 待确认，严禁编造\n"
    "- stock_status: 字符串，只能是 在售、售罄、紧张、待确认 之一\n"
    "- highlights: 字符串，包含颜色、材质、尺寸/形状、包装特征与备注卖点"
)


def parse_voice_note(note: str) -> Dict[str, str]:
    """从店主口语备注中提取价格与可选库存状态（纯本地规则，作为模型兜底）。

    示例：
        "这个卖10元" -> {"price": "10元", "stock_status": ""}
        "冰美式大杯22块5" -> {"price": "22.5元", "stock_status": ""}
        "售罄了" -> {"price": "", "stock_status": "售罄"}
        "只剩几个，卖15块" -> {"price": "15元", "stock_status": "紧张"}
    """
    text = str(note or "").strip()
    if not text:
        return {"price": "", "stock_status": ""}

    price = ""
    # 1. 匹配 "22块5" / "22元5" / "22块半" / "10元" / "19.9块"
    m_yuan_jiao = re.search(r"(\d+)\s*[块元]\s*([0-9])\b", text)
    m_half = re.search(r"(\d+)\s*[块元]\s*半", text)
    m_std = re.search(r"(?:[¥￥]\s*(\d+(?:\.\d{1,2})?))|(?:(\d+(?:\.\d{1,2})?)\s*(?:元|块钱|块|RMB|rmb))", text)
    if m_yuan_jiao:
        price = f"{m_yuan_jiao.group(1)}.{m_yuan_jiao.group(2)}元"
    elif m_half:
        price = f"{m_half.group(1)}.5元"
    elif m_std:
        num_str = m_std.group(1) or m_std.group(2)
        if num_str:
            price = f"{num_str.rstrip('0').rstrip('.') if '.' in num_str else num_str}元"

    stock_status = ""
    if any(kw in text for kw in ("售罄", "卖完", "卖光", "缺货", "没货", "无货", "断货")):
        stock_status = "售罄"
    elif any(kw in text for kw in ("只剩", "紧张", "不多", "少量", "最后几", "最后一个", "快没")):
        stock_status = "紧张"
    elif any(kw in text for kw in ("在售", "有货", "现货", "充足", "正常卖", "新到")):
        stock_status = "在售"

    return {"price": price, "stock_status": stock_status}


def _redact_secret(text: str, secret: str) -> str:
    """对错误文本中的 API Key 与常见 Bearer 凭证进行脱敏。"""
    result = str(text or "")
    if secret and len(secret) >= 4:
        result = result.replace(secret, "***")
    result = re.sub(r"(Bearer\s+)[A-Za-z0-9._\-]+", r"\1***", result, flags=re.IGNORECASE)
    result = re.sub(r"(sk-[A-Za-z0-9_\-]{6,})", "sk-***", result)
    return result


def _strip_data_url_prefix(image_base64: str) -> Tuple[str, str]:
    """剥离 data URL 前缀，返回 (mime_type, raw_base64)。"""
    raw = (image_base64 or "").strip()
    if raw.startswith("data:"):
        match = re.match(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.+)$", raw, flags=re.DOTALL)
        if not match:
            raise ValueError("图片 Data URL 格式不正确，需要 image/* 的 base64 编码")
        return match.group(1).lower(), match.group(2).strip()
    return "image/png", raw


def _detect_mime_from_bytes(data: bytes, fallback: str = "image/png") -> str:
    """根据图片魔数推断 MIME 类型。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return fallback


def validate_image_base64(image_base64: str, max_bytes: int = MAX_IMAGE_BYTES) -> Tuple[str, str]:
    """校验并返回规范化的 (mime_type, clean_base64)。"""
    mime, b64 = _strip_data_url_prefix(image_base64)
    compact = re.sub(r"\s+", "", b64)
    if not compact:
        raise ValueError("图片数据为空")
    # 快速估算解码后字节数，防止超大字符串占用内存
    estimated = (len(compact) * 3) // 4
    if estimated > max_bytes + 4096:
        raise ValueError(f"图片体积超过限制（最大 {max_bytes // (1024 * 1024)} MB）")
    try:
        decoded = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("图片 Base64 编码无效") from exc
    if not decoded:
        raise ValueError("图片解码后为空")
    if len(decoded) > max_bytes:
        raise ValueError(f"图片体积超过限制（最大 {max_bytes // (1024 * 1024)} MB）")
    detected_mime = _detect_mime_from_bytes(decoded, fallback=mime)
    return detected_mime, compact


def _strip_code_fences_and_preamble(raw_text: str) -> str:
    """剥离思维链块、Markdown 代码围栏与前后导语，提取最可能的 JSON 片段。"""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("OCR 返回内容为空")

    # 0. 先剥离 <think>...</think> 推理思维链，避免内部括号干扰 JSON 提取
    text = re.sub(r"<think>[\s\S]*?</think>", "", text, flags=re.IGNORECASE).strip()
    if not text:
        raise ValueError("OCR 返回内容仅包含思维链，缺少 JSON 结果")

    # 1. 优先提取 ```json ... ``` 或 ``` ... ``` 代码块内容
    fence_match = re.search(r"```(?:json|JSON)?\s*([\s\S]*?)```", text)
    if fence_match:
        text = fence_match.group(1).strip()

    # 2. 若直接就是有效 JSON，直接返回
    if (text.startswith("[") and text.endswith("]")) or (
        text.startswith("{") and text.endswith("}")
    ):
        return text

    # 3. 剥离前后导语：定位首个 '[' 或 '{' 并匹配对应括号闭合位置
    start_arr = text.find("[")
    start_obj = text.find("{")
    candidates: List[int] = [i for i in (start_arr, start_obj) if i != -1]
    if not candidates:
        raise ValueError("未在 OCR 返回文本中找到 JSON 数组或对象")

    start = min(candidates)
    open_ch = text[start]
    close_ch = "]" if open_ch == "[" else "}"
    depth = 0
    in_string = False
    escaped = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[start : idx + 1].strip()

    raise ValueError("OCR 返回的 JSON 括号未正确闭合")


def _normalize_item(item: Any) -> Optional[Dict[str, str]]:
    """将单条 OCR 商品对象规范化为标准字典。"""
    if not isinstance(item, dict):
        return None

    name = str(item.get("name") or item.get("item") or item.get("title") or "").strip()
    if not name:
        return None

    raw_aliases = item.get("aliases", "")
    if isinstance(raw_aliases, list):
        aliases = ",".join(str(x).strip() for x in raw_aliases if str(x).strip())
    else:
        aliases = str(raw_aliases or "").strip()

    category = str(item.get("category") or "通用").strip() or "通用"

    raw_price = item.get("price", "待确认")
    if isinstance(raw_price, (int, float)):
        price = f"{raw_price:g}元"
    else:
        price = str(raw_price if raw_price is not None else "待确认").strip() or "待确认"

    stock_raw = str(item.get("stock_status") or item.get("stock") or "在售").strip()
    if stock_raw in ("有货", "现货", "正常", "available", "in_stock"):
        stock_status = "在售"
    elif stock_raw in ("缺货", "卖完", "无货", "sold_out", "out_of_stock"):
        stock_status = "售罄"
    elif stock_raw in ("少量", "紧缺", "low", "limited"):
        stock_status = "紧张"
    elif stock_raw in ALLOWED_STOCK_STATUSES:
        stock_status = stock_raw
    else:
        stock_status = "待确认"

    raw_highlights = item.get("highlights") or item.get("notes") or item.get("desc") or ""
    if isinstance(raw_highlights, list):
        highlights = "；".join(str(x).strip() for x in raw_highlights if str(x).strip())
    else:
        highlights = str(raw_highlights or "").strip()

    return {
        "name": name[:80],
        "aliases": aliases[:160],
        "category": category[:40],
        "price": price[:40],
        "stock_status": stock_status,
        "highlights": highlights[:240],
    }


def parse_ocr_response(raw_text: str) -> List[Dict[str, str]]:
    """解析模型返回文本为规范化的商品列表。

    兼容：
    - 纯 JSON 数组
    - 带 Markdown ```json 代码围栏与前后导语
    - 包裹在 {"items": [...]} / {"catalog": [...]} / {"products": [...]} 中的对象
    """
    json_str = _strip_code_fences_and_preamble(raw_text)
    try:
        parsed = json.loads(json_str)
    except json.JSONDecodeError as exc:
        raise ValueError(f"OCR JSON 解析失败：{exc.msg}") from exc

    if isinstance(parsed, dict):
        for key in ("items", "catalog", "products", "list", "data"):
            if isinstance(parsed.get(key), list):
                parsed = parsed[key]
                break
        else:
            raise ValueError("OCR JSON 对象缺少商品数组字段（items）")

    if not isinstance(parsed, list):
        raise ValueError("OCR JSON 顶层结构必须为商品数组")

    items: List[Dict[str, str]] = []
    for entry in parsed:
        normalized = _normalize_item(entry)
        if normalized is not None:
            items.append(normalized)

    if not items:
        raise ValueError("未从识别结果中提取到有效商品记录")
    return items


def _build_chat_endpoint(base_url: str) -> str:
    """根据 base_url 规范拼接 /chat/completions 端点。"""
    cleaned = (base_url or DEFAULT_MAP_BASE_URL).strip().rstrip("/")
    if cleaned.endswith("/chat/completions"):
        return cleaned
    return f"{cleaned}/chat/completions"


def _extract_assistant_content(payload: Dict[str, Any]) -> str:
    """从 OpenAI 兼容响应体中提取助手文本内容。"""
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("OCR API 响应缺少 choices 字段")
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    if not isinstance(message, dict):
        raise ValueError("OCR API 响应缺少 message 字段")
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text", "")))
        return "\n".join(parts)
    raise ValueError("OCR API 响应中的 content 格式不支持")


def import_catalog_from_image(
    image_base64: str,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT_SEC,
) -> Dict[str, Any]:
    """调用 MAP API 识别价目表图片并返回结构化商品列表。

    返回字典结构：
        成功: {"ok": True, "model": str, "items": [...], "count": int, "error": ""}
        失败: {"ok": False, "model": str, "items": [], "count": 0, "error": str}
    """
    resolved_key = (api_key or os.environ.get("MODELBEST_API_KEY") or "").strip()
    resolved_url = (base_url or os.environ.get("MODELBEST_BASE_URL") or DEFAULT_MAP_BASE_URL).strip()
    resolved_model = (model or os.environ.get("DESK_GREETER_OCR_MODEL") or DEFAULT_OCR_MODEL).strip()

    if not resolved_key:
        return {
            "ok": False,
            "model": resolved_model,
            "items": [],
            "count": 0,
            "error": "未配置 MODELBEST_API_KEY（请在环境变量或管理后台设置后重试）",
        }

    try:
        mime, clean_b64 = validate_image_base64(image_base64)
    except ValueError as exc:
        return {
            "ok": False,
            "model": resolved_model,
            "items": [],
            "count": 0,
            "error": str(exc),
        }

    endpoint = _build_chat_endpoint(resolved_url)
    request_body = {
        "model": resolved_model,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "请识别这张价目表/菜单图片中的所有商品，严格按 JSON 数组输出。",
                    },
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{clean_b64}"},
                    },
                ],
            },
        ],
    }

    data = json.dumps(request_body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {resolved_key}",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=max(5, int(timeout))) as resp:
            resp_raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            detail = ""
        safe_detail = _redact_secret(detail, resolved_key)
        return {
            "ok": False,
            "model": resolved_model,
            "items": [],
            "count": 0,
            "error": f"OCR API HTTP {exc.code} 错误：{safe_detail or '请检查模型名与 Key 权限'}",
        }
    except urllib.error.URLError as exc:
        safe_reason = _redact_secret(str(exc.reason), resolved_key)
        return {
            "ok": False,
            "model": resolved_model,
            "items": [],
            "count": 0,
            "error": f"OCR API 网络请求失败：{safe_reason}",
        }
    except Exception as exc:
        safe_msg = _redact_secret(str(exc), resolved_key)
        return {
            "ok": False,
            "model": resolved_model,
            "items": [],
            "count": 0,
            "error": f"OCR API 调用异常：{safe_msg}",
        }

    try:
        payload = json.loads(resp_raw)
        content = _extract_assistant_content(payload)
        items = parse_ocr_response(content)
    except ValueError as exc:
        safe_msg = _redact_secret(str(exc), resolved_key)
        return {
            "ok": False,
            "model": resolved_model,
            "items": [],
            "count": 0,
            "error": safe_msg,
        }
    except json.JSONDecodeError:
        return {
            "ok": False,
            "model": resolved_model,
            "items": [],
            "count": 0,
            "error": "OCR API 返回体不是合法 JSON",
        }

    return {
        "ok": True,
        "model": resolved_model,
        "items": items,
        "count": len(items),
        "error": "",
    }


def _parse_single_product_response(raw_text: str) -> Dict[str, str]:
    """解析单件商品视觉识别返回文本为规范化商品字典。"""
    json_str = _strip_code_fences_and_preamble(raw_text)
    try:
        parsed = json.loads(json_str)
    except json.JSONDecodeError as exc:
        raise ValueError(f"商品识别 JSON 解析失败：{exc.msg}") from exc

    candidate: Any = None
    if isinstance(parsed, dict):
        if isinstance(parsed.get("item"), dict):
            candidate = parsed["item"]
        elif isinstance(parsed.get("items"), list) and parsed["items"]:
            candidate = parsed["items"][0]
        else:
            candidate = parsed
    elif isinstance(parsed, list) and parsed:
        candidate = parsed[0]

    normalized = _normalize_item(candidate)
    if normalized is None:
        raise ValueError("未从商品识别结果中提取到有效的商品名称")
    return normalized


def _default_post_json(
    endpoint: str,
    request_body: Dict[str, Any],
    headers: Dict[str, str],
    timeout: int,
) -> Tuple[int, str]:
    """使用标准库 urllib 发送 JSON POST 请求。"""
    data = json.dumps(request_body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(endpoint, data=data, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=max(5, int(timeout))) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        status = getattr(resp, "status", 200)
        return int(status), raw


def describe_product_from_image(
    image_base64: str,
    note: str = "",
    api_key: Optional[str] = None,
    base_url: Optional[str] = DEFAULT_MAP_BASE_URL,
    model: Optional[str] = DEFAULT_OCR_MODEL,
    timeout: int = DEFAULT_TIMEOUT_SEC,
    http_sender: Optional[Any] = None,
) -> Dict[str, Any]:
    """识别单件无文字商品的外观特征，并结合店主口语备注输出单条标准商品。

    Args:
        image_base64: 商品图片 base64（可含 data URL 前缀）
        note: 店主口语备注（如“这个卖10元”“售罄了”）
        api_key: MAP API Key，留空则读取环境变量 MODELBEST_API_KEY
        base_url: MAP OpenAI 兼容端点基地址
        model: 视觉模型名，默认 MiniCPM-V-4.7-35B-A3B
        timeout: 请求超时秒数
        http_sender: 可注入 HTTP 发送器，签名为 (url, body, headers, timeout) -> (status, text)

    Returns:
        成功: {"ok": True, "model": str, "item": dict, "voice_note": dict, "error": ""}
        失败: {"ok": False, "model": str, "item": None, "voice_note": dict, "error": str}
    """
    resolved_key = (api_key or os.environ.get("MODELBEST_API_KEY") or "").strip()
    resolved_url = (base_url or os.environ.get("MODELBEST_BASE_URL") or DEFAULT_MAP_BASE_URL).strip()
    resolved_model = (model or os.environ.get("DESK_GREETER_OCR_MODEL") or DEFAULT_OCR_MODEL).strip()
    voice_info = parse_voice_note(note)

    if not resolved_key:
        return {
            "ok": False,
            "model": resolved_model,
            "item": None,
            "voice_note": voice_info,
            "error": "未配置 MODELBEST_API_KEY（请在环境变量或管理后台设置后重试）",
        }

    try:
        mime, clean_b64 = validate_image_base64(image_base64)
    except ValueError as exc:
        return {
            "ok": False,
            "model": resolved_model,
            "item": None,
            "voice_note": voice_info,
            "error": str(exc),
        }

    endpoint = _build_chat_endpoint(resolved_url)
    user_text = (
        f"请识别图片中的这件商品的外观特征（品类、颜色、形状、材质、包装细节），"
        f"并结合店主口语备注生成单个 JSON 对象。\n店主口语备注：{note.strip() or '无'}"
    )
    request_body = {
        "model": resolved_model,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": PRODUCT_VISION_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_text},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{clean_b64}"},
                    },
                ],
            },
        ],
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {resolved_key}",
    }

    sender = http_sender or _default_post_json
    try:
        sender_res = sender(endpoint, request_body, headers, max(5, int(timeout)))
        if isinstance(sender_res, tuple) and len(sender_res) == 2:
            status_code, resp_raw = int(sender_res[0]), str(sender_res[1])
            if not (200 <= status_code < 300):
                safe_detail = _redact_secret(resp_raw[:300], resolved_key)
                return {
                    "ok": False,
                    "model": resolved_model,
                    "item": None,
                    "voice_note": voice_info,
                    "error": f"商品识别 API HTTP {status_code} 错误：{safe_detail or '请检查模型名与 Key 权限'}",
                }
        else:
            resp_raw = str(sender_res)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            detail = ""
        safe_detail = _redact_secret(detail, resolved_key)
        return {
            "ok": False,
            "model": resolved_model,
            "item": None,
            "voice_note": voice_info,
            "error": f"商品识别 API HTTP {exc.code} 错误：{safe_detail or '请检查模型名与 Key 权限'}",
        }
    except urllib.error.URLError as exc:
        safe_reason = _redact_secret(str(exc.reason), resolved_key)
        return {
            "ok": False,
            "model": resolved_model,
            "item": None,
            "voice_note": voice_info,
            "error": f"商品识别 API 网络请求失败：{safe_reason}",
        }
    except Exception as exc:
        safe_msg = _redact_secret(str(exc), resolved_key)
        return {
            "ok": False,
            "model": resolved_model,
            "item": None,
            "voice_note": voice_info,
            "error": f"商品识别 API 调用异常：{safe_msg}",
        }

    try:
        payload = json.loads(resp_raw)
        content = _extract_assistant_content(payload)
        item = _parse_single_product_response(content)
    except ValueError as exc:
        return {
            "ok": False,
            "model": resolved_model,
            "item": None,
            "voice_note": voice_info,
            "error": _redact_secret(str(exc), resolved_key),
        }
    except json.JSONDecodeError:
        return {
            "ok": False,
            "model": resolved_model,
            "item": None,
            "voice_note": voice_info,
            "error": "商品识别 API 返回体不是合法 JSON",
        }

    # 用本地口语解析结果兜底补齐价格与库存状态
    if voice_info["price"] and (not item.get("price") or item["price"] == "待确认"):
        item["price"] = voice_info["price"]
    if voice_info["stock_status"] and (
        voice_info["stock_status"] in ("售罄", "紧张")
        or item.get("stock_status") == "待确认"
    ):
        item["stock_status"] = voice_info["stock_status"]

    return {
        "ok": True,
        "model": resolved_model,
        "item": item,
        "voice_note": voice_info,
        "error": "",
    }
