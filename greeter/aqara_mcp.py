"""Aqara 官方 Streamable HTTP MCP 门店场景联动模块（纯标准库，零第三方依赖）。

安全边界：
1. 仅支持店长在管理台显式绑定的两个白名单场景：
   - open_shop：开店营业（例如开启门店灯光/窗帘，切为「营业中」）
   - close_shop：闭店下班（例如关闭全屋灯光、摄像头安防就位，切为「已打烊」并输出今日复盘摘要）
2. 禁止任意设备控制、禁止自动重试写操作、禁止将 Bearer Token 写入日志/响应/Git。
3. 严格区分「场景已触发」「未配置未触发」「调用失败」，严禁在未执行或失败时谎称已关灯或安防已就位。
"""

from __future__ import annotations

import hmac
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from greeter import storage as storage_mod

DEFAULT_AQARA_CONFIG_PATH = Path(__file__).resolve().parent.parent / "data" / "aqara_mcp.json"
DEFAULT_TIMEOUT_SECONDS = 12.0
DEFAULT_SCENE_COOLDOWN_SECONDS = 30.0
DEFAULT_DEMO_COOLDOWN_SECONDS = 2.0
ALLOWED_ACTIONS = ("open_shop", "close_shop")
ALLOWED_DEMO_ACTIONS = ("list", "status", "scene", "light_on", "light_off", "light_adjust")

_ACTION_LABELS = {
    "open_shop": ("开店营业", "营业中"),
    "close_shop": ("闭店下班", "已打烊"),
}
_scene_cooldown_lock = threading.Lock()
_scene_execution_lock = threading.Lock()
_demo_execution_lock = threading.Lock()
_last_scene_exec: dict[str, float] = {}
_last_demo_exec: dict[str, float] = {}

_LIGHT_DEVICE_TYPES = frozenset({
    "light",
    "lightstrip",
    "lighting",
    "lamp",
    "bulb",
    "ceilinglight",
    "spotlight",
    "downlight",
    "dimmer",
    "switch",
    "wallswitch",
    "relay",
})
_BLOCKED_DEVICE_KEYWORDS = (
    "门锁", "lock", "安防", "报警", "警报", "alarm", "guard", "camera", "摄像",
    "燃气", "烟雾", "水浸", "门窗传感器", "人体传感器", "存在传感器", "温湿度",
)
_LIGHT_NAME_KEYWORDS = (
    "灯", "射灯", "筒灯", "吊灯", "吸顶", "灯带", "轨道灯", "格栅", "洗墙",
    "台灯", "壁灯", "氛围", "主灯", "辅灯", "照明", "light", "lamp",
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止跟随 HTTP 3xx 重定向，防止 Authorization Bearer 跨站泄露。"""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def _default_http_post_with_headers(
    url: str,
    body: bytes,
    headers: dict[str, str],
    timeout_seconds: float,
) -> tuple[int, str, dict[str, str]]:
    """使用标准库 urllib 发送 MCP JSON-RPC POST 请求，返回 (status, raw, resp_headers)，禁止自动重定向。"""
    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(url=url, data=body, headers=headers, method="POST")
    try:
        with opener.open(req, timeout=timeout_seconds) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read().decode("utf-8", errors="replace")
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return int(status), raw, resp_headers
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        return int(exc.code), raw, resp_headers


def _default_http_post(
    url: str,
    body: bytes,
    headers: dict[str, str],
    timeout_seconds: float,
) -> tuple[int, str]:
    status, raw, _ = _default_http_post_with_headers(url, body, headers, timeout_seconds)
    return status, raw


HttpPostFn = Callable[[str, bytes, dict[str, str], float], tuple[int, str]]


def _validate_mcp_url(url: str) -> str:
    """仅允许 https://（或本机单测 127.0.0.1/localhost）的 MCP 端点。"""
    raw = str(url or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme == "https" and parsed.netloc:
        return raw
    if parsed.scheme == "http" and (parsed.hostname or "") in ("127.0.0.1", "localhost"):
        return raw
    raise ValueError("Aqara MCP 地址仅支持 HTTPS（本地模拟仅限 127.0.0.1）")


def _mask_endpoint(url: str) -> str:
    """仅返回主机名，隐藏路径与查询串。"""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}/<redacted>"
    except Exception:
        pass
    return "<redacted>"


def _sanitize_demo_scenes(raw: Any) -> list[dict[str, str]]:
    """清洗演示灯光场景白名单，去重并限制上限。"""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip() or sid
        if not sid or sid in seen:
            continue
        seen.add(sid)
        out.append({"id": sid[:120], "name": name[:80]})
        if len(out) >= 30:
            break
    return out


def _sanitize_demo_lights(raw: Any) -> list[dict[str, str]]:
    """清洗演示单灯白名单，去重、过滤高危非照明设备并限制上限。"""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        lid = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip() or lid
        room = str(item.get("room") or "").strip()
        dtype = str(item.get("device_type") or "").strip()
        if not lid or lid in seen:
            continue
        if _is_blocked_device(name, dtype):
            continue
        seen.add(lid)
        out.append({
            "id": lid[:120],
            "name": name[:80],
            "room": room[:60],
            "device_type": dtype[:40],
        })
        if len(out) >= 50:
            break
    return out


def _is_blocked_device(name: str, device_type: str = "") -> bool:
    """硬拦截门锁/安防/摄像头/传感器，绝不允许进入控灯白名单。"""
    joined = f"{name} {device_type}".lower()
    return any(kw in joined for kw in _BLOCKED_DEVICE_KEYWORDS)


def _is_light_candidate(name: str, device_type: str = "") -> bool:
    """判断 Aqara 设备端点是否属于可演示照明/开关灯具。"""
    if _is_blocked_device(name, device_type):
        return False
    norm_type = re.sub(r"[^a-z0-9]", "", str(device_type or "").lower())
    if norm_type in _LIGHT_DEVICE_TYPES:
        return True
    name_l = str(name or "").lower()
    return any(kw in name_l for kw in _LIGHT_NAME_KEYWORDS)


def load_aqara_config(config_path: str | Path = DEFAULT_AQARA_CONFIG_PATH) -> dict[str, Any]:
    """读取板端私有 Aqara MCP 配置文件，缺失时返回空默认结构。"""
    path = Path(config_path)
    default: dict[str, Any] = {
        "enabled": False,
        "allow_voice_control": False,
        "voice_passphrase": "",
        "mcp_url": "",
        "token": "",
        "open_scene_id": "",
        "open_scene_name": "",
        "close_scene_id": "",
        "close_scene_name": "",
        "scene_tool_name": "scene_run",
        "scene_id_param": "sceneId",
        "demo_lighting_enabled": False,
        "demo_scenes": [],
        "demo_lights": [],
    }
    if not path.is_file():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            default.update(data)
    except Exception:
        pass
    default["demo_lighting_enabled"] = bool(default.get("demo_lighting_enabled"))
    default["demo_scenes"] = _sanitize_demo_scenes(default.get("demo_scenes"))
    default["demo_lights"] = _sanitize_demo_lights(default.get("demo_lights"))
    return default


def save_aqara_config(
    updates: dict[str, Any],
    config_path: str | Path = DEFAULT_AQARA_CONFIG_PATH,
) -> dict[str, Any]:
    """原子保存私有 Aqara MCP 配置并收紧文件权限为 0600；token 留空时保留原值。"""
    path = Path(config_path)
    current = load_aqara_config(path)
    if "enabled" in updates:
        current["enabled"] = bool(updates.get("enabled"))
    if "allow_voice_control" in updates:
        current["allow_voice_control"] = bool(updates.get("allow_voice_control"))
    if "demo_lighting_enabled" in updates:
        current["demo_lighting_enabled"] = bool(updates.get("demo_lighting_enabled"))
    if "demo_scenes" in updates:
        current["demo_scenes"] = _sanitize_demo_scenes(updates.get("demo_scenes"))
    if "demo_lights" in updates:
        current["demo_lights"] = _sanitize_demo_lights(updates.get("demo_lights"))
    if "voice_passphrase" in updates:
        phrase = str(updates.get("voice_passphrase") or "").strip()
        if phrase:
            current["voice_passphrase"] = phrase
    if updates.get("clear_passphrase"):
        current["voice_passphrase"] = ""
    if "mcp_url" in updates:
        url_val = str(updates.get("mcp_url") or "").strip()
        current["mcp_url"] = _validate_mcp_url(url_val) if url_val else ""
    if "token" in updates:
        tok = str(updates.get("token") or "").strip()
        if tok:
            current["token"] = tok
    if updates.get("clear_token"):
        current["token"] = ""
    for key in (
        "open_scene_id",
        "open_scene_name",
        "close_scene_id",
        "close_scene_name",
        "scene_tool_name",
        "scene_id_param",
    ):
        if key in updates:
            current[key] = str(updates.get(key) or "").strip()

    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(current, ensure_ascii=False, indent=2)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=".aqara_mcp.", delete=False
    ) as tmp:
        tmp_path = Path(tmp.name)
        tmp.write(raw)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, path)
    return current


def get_public_aqara_status(config_path: str | Path = DEFAULT_AQARA_CONFIG_PATH) -> dict[str, Any]:
    """返回脱敏后的 Aqara MCP 配置状态（永不包含明文 Token）。"""
    cfg = load_aqara_config(config_path)
    return {
        "enabled": bool(cfg.get("enabled")),
        "allow_voice_control": bool(cfg.get("allow_voice_control")),
        "has_voice_passphrase": bool(str(cfg.get("voice_passphrase") or "").strip()),
        "mcp_url_masked": _mask_endpoint(str(cfg.get("mcp_url") or "")),
        "has_mcp_url": bool(str(cfg.get("mcp_url") or "").strip()),
        "has_token": bool(str(cfg.get("token") or "").strip()),
        "open_scene_id": str(cfg.get("open_scene_id") or ""),
        "open_scene_name": str(cfg.get("open_scene_name") or ""),
        "close_scene_id": str(cfg.get("close_scene_id") or ""),
        "close_scene_name": str(cfg.get("close_scene_name") or ""),
        "scene_tool_name": str(cfg.get("scene_tool_name") or "scene_run"),
        "scene_id_param": str(cfg.get("scene_id_param") or "sceneId"),
        "demo_lighting_enabled": bool(cfg.get("demo_lighting_enabled")),
        "demo_scenes": list(cfg.get("demo_scenes") or []),
        "demo_lights": list(cfg.get("demo_lights") or []),
    }


def _decode_mcp_response(raw: str) -> dict[str, Any]:
    """解析 Streamable HTTP 返回的 JSON 或 SSE data: 帧，识别协议与业务级错误。"""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("MCP 返回为空")
    lines = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")]
    for chunk in reversed(lines or [text]):
        if not chunk or chunk == "[DONE]":
            continue
        envelope = json.loads(chunk)
        if not isinstance(envelope, dict):
            continue
        if envelope.get("error"):
            err = envelope["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise ValueError(f"MCP RPC 错误: {str(msg)[:120]}")
        if "result" not in envelope:
            continue
        result = envelope["result"]
        if not isinstance(result, dict):
            raise ValueError("MCP result 格式异常")
        if result.get("isError"):
            blocks = result.get("content") or []
            detail = ""
            if blocks and isinstance(blocks[0], dict):
                detail = str(blocks[0].get("text") or "")[:120]
            raise ValueError(f"MCP 工具返回错误: {detail or 'unknown'}")
        return result
    raise ValueError("MCP 未返回有效 result")


def _check_business_error(obj: Any) -> None:
    """递归检查 Aqara structuredContent 中的业务错误（如 ERROR.MultiHomesNeedChoice）。"""
    if isinstance(obj, dict):
        code = str(obj.get("code") or "")
        msg = str(obj.get("message") or "")
        if code == "ERROR.MultiHomesNeedChoice" or "ERROR.MultiHomesNeedChoice" in msg:
            raise ValueError("Aqara 账号存在多个家庭，请先在管理台填写门店家庭名并点击「切换门店家庭」，再拉取场景列表")
        if code.startswith("ERROR."):
            raise ValueError(f"Aqara 业务错误: {code} {msg[:80]}".strip())
        for key in ("result", "outputs", "data"):
            if key in obj:
                _check_business_error(obj[key])
        if "business error" in msg.lower():
            raise ValueError(f"Aqara 业务错误: {msg[:100]}")


def _extract_payload(result: dict[str, Any]) -> Any:
    """从 MCP result 中提取 structuredContent 或 content[].text 中的 JSON 负载。"""
    if result.get("structuredContent") is not None:
        sc = result["structuredContent"]
        _check_business_error(sc)
        return sc
    blocks = result.get("content") or []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        raw_text = str(block.get("text") or "").strip()
        if not raw_text:
            continue
        if "ERROR.MultiHomesNeedChoice" in raw_text:
            raise ValueError("Aqara 账号存在多个家庭，请先在 Aqara MCP 中选定门店家庭")
        if re.search(r"\bERROR\.[A-Za-z0-9_]+\b", raw_text):
            raise ValueError(f"Aqara 业务错误: {raw_text[:120]}")
        # 去掉可能的 ```json ... ``` 围栏
        fenced = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.I | re.S).strip()
        try:
            return json.loads(fenced)
        except json.JSONDecodeError:
            return {"raw_text": raw_text[:300]}
    return {}


def parse_homes(payload: Any) -> list[dict[str, str]]:
    """兼容 Aqara 官方 outputs 二维表格(['home name', 'home id'])与 JSON 列表，提取 [{id, name}]。"""
    homes: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(hid: Any, name: Any) -> None:
        h_name = str(name or "").strip()
        h_id = str(hid or "").strip() or h_name
        key = h_name or h_id
        if not key or key in seen:
            return
        seen.add(key)
        homes.append({"id": h_id, "name": h_name or h_id})

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            outputs = node.get("outputs")
            if isinstance(outputs, list) and len(outputs) >= 2 and isinstance(outputs[0], list):
                headers = [str(h or "").strip().lower() for h in outputs[0]]
                keys = [re.sub(r"[ _-]", "", h) for h in headers]
                name_idx = next((keys.index(k) for k in ("homename", "家庭名称", "家庭名", "name", "名称") if k in keys), None)
                id_idx = next((keys.index(k) for k in ("homeid", "家庭id", "id") if k in keys), None)
                if name_idx is not None or id_idx is not None:
                    for row in outputs[1:]:
                        if isinstance(row, list):
                            nm = row[name_idx] if name_idx is not None and name_idx < len(row) else ""
                            hid = row[id_idx] if id_idx is not None and id_idx < len(row) else nm
                            _add(hid, nm)
                    if homes:
                        return
            for key in ("homes", "households", "data", "list", "items", "result"):
                if key in node:
                    _walk(node[key])
            if any(k in node for k in ("homeName", "home_name", "homeId", "home_id")):
                nm = node.get("homeName") or node.get("home_name") or node.get("name") or ""
                hid = node.get("homeId") or node.get("home_id") or nm
                _add(hid, nm)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(payload)
    return homes


def parse_scenes(payload: Any) -> list[dict[str, str]]:
    """兼容 Aqara 官方 outputs 二维表格和 JSON 对象列表，提取 [{id, name}]。"""
    scenes: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(sid: Any, name: Any) -> None:
        s_id = str(sid or "").strip()
        s_name = str(name or "").strip() or s_id
        if not s_id or s_id in seen:
            return
        seen.add(s_id)
        scenes.append({"id": s_id, "name": s_name})

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            # 兼容 R4 实测的 outputs 二维表格：[[headers...], [row1...], ...]
            outputs = node.get("outputs")
            if isinstance(outputs, list) and len(outputs) >= 2 and isinstance(outputs[0], list):
                headers = [str(h or "").strip().lower() for h in outputs[0]]
                keys = [re.sub(r"[ _-]", "", h) for h in headers]
                id_idx = next((keys.index(k) for k in ("sceneid", "场景id", "场景编号", "id") if k in keys), None)
                name_idx = next((keys.index(k) for k in ("scenename", "场景名称", "场景名", "name", "名称") if k in keys), None)
                if id_idx is not None:
                    for row in outputs[1:]:
                        if isinstance(row, list) and id_idx < len(row):
                            nm = row[name_idx] if name_idx is not None and name_idx < len(row) else row[id_idx]
                            _add(row[id_idx], nm)
                    if scenes:
                        return
            # 常见列表容器
            for key in ("scenes", "data", "list", "items", "result"):
                if key in node:
                    _walk(node[key])
            # 单条场景对象
            if any(k in node for k in ("sceneId", "scene_id")):
                sid = node.get("sceneId") or node.get("scene_id")
                nm = node.get("sceneName") or node.get("scene_name") or node.get("name") or sid
                _add(sid, nm)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(payload)
    return scenes


def parse_lights(payload: Any) -> list[dict[str, str]]:
    """兼容 Aqara 官方 outputs 二维表与 JSON 列表，仅提取可演示的照明/开关灯具端点。"""
    lights: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(eid: Any, ep_name: Any, dev_name: Any, dev_type: Any, room: Any) -> None:
        clean_id = str(eid or "").strip()
        if not clean_id or clean_id in seen:
            return
        ep = str(ep_name or "").strip()
        dn = str(dev_name or "").strip()
        name = ep or dn or clean_id
        dtype = str(dev_type or "").strip()
        rm = str(room or "").strip()
        if not _is_light_candidate(f"{name} {dn}", dtype):
            return
        seen.add(clean_id)
        lights.append({
            "id": clean_id,
            "name": name,
            "room": rm,
            "device_type": dtype or "Light",
        })

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            outputs = node.get("outputs")
            if isinstance(outputs, list) and len(outputs) >= 2 and isinstance(outputs[0], list):
                headers = [str(h or "").strip().lower() for h in outputs[0]]
                keys = [re.sub(r"[ _-]", "", h) for h in headers]
                id_idx = next((keys.index(k) for k in ("endpointid", "deviceid", "did", "id") if k in keys), None)
                ep_idx = next((keys.index(k) for k in ("endpointname", "名称", "name") if k in keys), None)
                dev_idx = next((keys.index(k) for k in ("devicename", "设备名称", "设备名") if k in keys), None)
                type_idx = next((keys.index(k) for k in ("devicetype", "设备类型", "type") if k in keys), None)
                room_idx = next((keys.index(k) for k in ("positionname", "roomname", "房间", "房间名", "位置") if k in keys), None)
                if id_idx is not None:
                    for row in outputs[1:]:
                        if isinstance(row, list) and id_idx < len(row):
                            _add(
                                row[id_idx],
                                row[ep_idx] if ep_idx is not None and ep_idx < len(row) else "",
                                row[dev_idx] if dev_idx is not None and dev_idx < len(row) else "",
                                row[type_idx] if type_idx is not None and type_idx < len(row) else "",
                                row[room_idx] if room_idx is not None and room_idx < len(row) else "",
                            )
                    return
            for key in ("devices", "endpoints", "lights", "data", "list", "items", "result"):
                if key in node:
                    _walk(node[key])
            if any(k in node for k in ("endpointId", "endpoint_id", "deviceId", "device_id")):
                _add(
                    node.get("endpointId") or node.get("endpoint_id") or node.get("deviceId") or node.get("device_id"),
                    node.get("endpointName") or node.get("endpoint_name") or node.get("name"),
                    node.get("deviceName") or node.get("device_name"),
                    node.get("deviceType") or node.get("device_type") or node.get("type"),
                    node.get("positionName") or node.get("position_name") or node.get("roomName") or node.get("room"),
                )
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(payload)
    return lights


_STATUS_PAIR_RE = re.compile(
    r"""['"]([a-zA-Z0-9_]+)['"]\s*:\s*(?:['"]([^'"]*)['"]|(-?\d+(?:\.\d+)?|true|false))"""
)


def parse_device_status(payload: Any, endpoint_id: str) -> dict[str, Any] | None:
    """解析 Aqara device_status_inquiry 回执中的开关/亮度/色温字段。"""
    target_id = str(endpoint_id or "").strip()

    def _parse_attrs(cell: Any) -> dict[str, str]:
        if isinstance(cell, dict):
            return {str(k).lower(): str(v).strip() for k, v in cell.items() if v is not None}
        raw = str(cell or "").strip()
        if not raw:
            return {}
        if raw.startswith("{") and raw.endswith("}"):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return {str(k).lower(): str(v).strip() for k, v in parsed.items() if v is not None}
            except json.JSONDecodeError:
                pass
            attrs: dict[str, str] = {}
            for m in _STATUS_PAIR_RE.finditer(raw):
                attrs[m.group(1).lower()] = (m.group(2) if m.group(2) is not None else m.group(3) or "").strip()
            if attrs:
                return attrs
        return {"status": raw}

    def _find_attrs(node: Any) -> dict[str, str] | None:
        if isinstance(node, dict):
            outputs = node.get("outputs")
            if isinstance(outputs, list) and len(outputs) >= 2 and isinstance(outputs[0], list):
                headers = [re.sub(r"[ _-]", "", str(h or "").strip().lower()) for h in outputs[0]]
                id_idx = next((headers.index(k) for k in ("endpointid", "deviceid", "id") if k in headers), None)
                st_idx = next((headers.index(k) for k in ("status", "state", "attributes") if k in headers), None)
                if st_idx is not None:
                    matched_row = None
                    for row in outputs[1:]:
                        if isinstance(row, list) and id_idx is not None and id_idx < len(row):
                            if str(row[id_idx]).strip() == target_id:
                                matched_row = row
                                break
                    if matched_row is None and len(outputs) == 2 and isinstance(outputs[1], list):
                        matched_row = outputs[1]
                    if matched_row is not None and st_idx < len(matched_row):
                        return _parse_attrs(matched_row[st_idx])
            for key in ("result", "data", "status"):
                if key in node and isinstance(node[key], (dict, list)):
                    found = _find_attrs(node[key])
                    if found:
                        return found
            if any(k in node for k in ("on_off", "brightness", "color_temperature", "online_offline")):
                return _parse_attrs(node)
        elif isinstance(node, list):
            for item in node:
                found = _find_attrs(item)
                if found:
                    return found
        return None

    attrs = _find_attrs(payload)
    if not attrs:
        return None
    online = str(attrs.get("online_offline") or "").lower() != "offline"
    raw_power = str(attrs.get("on_off") or attrs.get("switch") or "").strip().lower()
    power = "on" if raw_power in ("on", "1", "true") else ("off" if raw_power in ("off", "0", "false") else None)
    brightness: int | None = None
    raw_bri = str(attrs.get("brightness") or "").strip().rstrip("%")
    if raw_bri.isdigit():
        val = int(raw_bri)
        if 0 <= val <= 100:
            brightness = val
    kelvin: int | None = None
    raw_ct = str(attrs.get("color_temperature") or "").strip().rstrip("Kk")
    if raw_ct.isdigit():
        val = int(raw_ct)
        if 1500 <= val <= 10000:
            kelvin = val
    color_val = str(attrs.get("color") or "").strip() or None
    return {
        "online": online,
        "power": power,
        "brightness": brightness,
        "color_temperature": kelvin,
        "color": color_val,
        "attributes": attrs,
    }


def _assert_write_ack(payload: Any, op_label: str) -> None:
    """统一校验 Aqara 写操作回执，无明确成功信号一律报错，绝不伪造成功。"""
    if not payload:
        raise ValueError(f"Aqara {op_label}未返回明确回执")
    if isinstance(payload, dict):
        inner = payload.get("result") if isinstance(payload.get("result"), dict) else payload
        if "raw_text" in inner:
            raw_t = str(inner.get("raw_text") or "").strip().lower()
            if any(bad in raw_t for bad in ("offline", "fail", "error", "离线", "失败", "拒绝", "超时", "未执行")):
                raise ValueError(f"Aqara {op_label}返回异常文本: {raw_t[:80]}")
            if not any(good in raw_t for good in ("success", "ok", "executed", "已执行", "成功")):
                raise ValueError(f"Aqara {op_label}未确认成功")
            return
        code = inner.get("code")
        if code is not None and str(code) not in ("0", "200"):
            raise ValueError(f"Aqara {op_label}返回错误码: {code}")
        if inner.get("ok") is False or inner.get("success") is False:
            raise ValueError(f"Aqara {op_label}被服务端拒绝")
        st = str(inner.get("status") or "").strip().lower()
        if st and st not in ("ok", "success", "executed", "done"):
            raise ValueError(f"Aqara {op_label}状态异常: {st}")
        msg_l = str(inner.get("message") or "").strip().lower()
        if any(bad in msg_l for bad in ("error", "fail", "offline", "失败", "离线", "拒绝")):
            raise ValueError(f"Aqara {op_label}返回异常: {msg_l[:80]}")
        has_ok_signal = (
            (code is not None and str(code) in ("0", "200"))
            or inner.get("ok") is True
            or inner.get("success") is True
            or st in ("ok", "success", "executed", "done")
            or any(good in msg_l for good in ("success", "succeeded", "ok", "成功", "已执行"))
        )
        if not has_ok_signal:
            raise ValueError(f"Aqara {op_label}缺少明确成功回执")
        return
    raise ValueError(f"Aqara {op_label}回执格式异常")


class AqaraMcpClient:
    """轻量零依赖 Aqara Streamable HTTP MCP 客户端（仅暴露场景发现、受控切换家庭与白名单执行）。"""

    def __init__(
        self,
        mcp_url: str,
        token: str,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        http_post: HttpPostFn | None = None,
    ) -> None:
        self.mcp_url = _validate_mcp_url(mcp_url)
        self.token = str(token or "").strip()
        self.timeout_seconds = max(2.0, float(timeout_seconds))
        self._custom_http_post = http_post
        self._http_post = http_post or _default_http_post
        self._session_id: str = ""
        self._req_id: int = 0

    def _post_json(self, payload: dict[str, Any]) -> tuple[int, str, dict[str, str]]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self.token}",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self._custom_http_post is not None:
            status, raw = self._custom_http_post(self.mcp_url, body, headers, self.timeout_seconds)
            return status, raw, {}
        return _default_http_post_with_headers(self.mcp_url, body, headers, self.timeout_seconds)

    def _ensure_session(self) -> None:
        """真实 Streamable HTTP 端点需先 initialize 取得 Mcp-Session-Id 并发送 notifications/initialized。"""
        if self._custom_http_post is not None or self._session_id:
            return
        self._req_id += 1
        status, raw, resp_headers = self._post_json(
            {
                "jsonrpc": "2.0",
                "id": self._req_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "deskgreeter", "version": "1.0"},
                },
            }
        )
        if not (200 <= status < 300):
            raise OSError(f"Aqara MCP 初始化失败 (HTTP {status})")
        _decode_mcp_response(raw)
        sid = str(resp_headers.get("mcp-session-id") or "").strip()
        if sid:
            self._session_id = sid
            # 通知服务端初始化完成（允许 202 / 200 空体）
            self._post_json({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.mcp_url or not self.token:
            raise ValueError("Aqara MCP 地址或 Token 未配置")
        self._ensure_session()
        self._req_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": self._req_id, "method": method}
        if params is not None:
            payload["params"] = params
        status, raw, _ = self._post_json(payload)
        if not (200 <= status < 300):
            raise OSError(f"Aqara MCP HTTP {status}")
        return _decode_mcp_response(raw)

    def discover_scene_run_schema(self) -> tuple[str, str]:
        """从 tools/list 动态识别 scene_run 工具名与场景 ID 参数名，回退安全默认值。"""
        result = self._rpc("tools/list", {})
        tools = result.get("tools") or []
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            name = str(tool.get("name") or "")
            if name in ("scene_run", "run_scene"):
                schema = tool.get("inputSchema") or {}
                props = schema.get("properties") if isinstance(schema, dict) else {}
                if isinstance(props, dict):
                    for candidate in ("scene_ids", "sceneId", "scene_id", "id", "scene", "sceneName", "name"):
                        if candidate in props:
                            return name, candidate
                return name, "scene_ids"
        return "scene_run", "scene_ids"

    def list_homes(self) -> list[dict[str, str]]:
        """只读拉取当前 Aqara 账号下的家庭列表（不自动切换）。"""
        result = self._rpc("tools/call", {"name": "all_homes_inquiry", "arguments": {}})
        payload = _extract_payload(result)
        return parse_homes(payload)

    def switch_home(self, home_name: str) -> dict[str, Any]:
        """仅在用户在管理台显式操作时切换 Aqara 账号当前家庭。"""
        clean = str(home_name or "").strip()
        if not clean:
            raise ValueError("门店家庭名称不能为空")
        result = self._rpc("tools/call", {"name": "switch_home", "arguments": {"home": clean}})
        payload = _extract_payload(result)
        return {"ok": True, "home": clean, "payload": payload}

    def list_scenes(self) -> tuple[list[dict[str, str]], str, str]:
        """只读拉取 Aqara 门店场景列表，并顺便探查 scene_run 入参名。"""
        tool_name, id_param = "scene_run", "scene_ids"
        try:
            tool_name, id_param = self.discover_scene_run_schema()
        except Exception:
            pass
        result = self._rpc("tools/call", {"name": "scene_base_inquiry", "arguments": {}})
        payload = _extract_payload(result)
        return parse_scenes(payload), tool_name, id_param

    def run_scene(self, scene_id: str, tool_name: str = "scene_run", id_param: str = "scene_ids") -> dict[str, Any]:
        """执行指定白名单场景，不自动重试写操作，避免重复开关灯。"""
        clean_id = str(scene_id or "").strip()
        if not clean_id:
            raise ValueError("场景 ID 不能为空")
        if tool_name not in ("scene_run", "run_scene"):
            raise ValueError("不允许调用非场景白名单工具")
        arg_val: Any = [clean_id] if id_param == "scene_ids" else clean_id
        result = self._rpc(
            "tools/call",
            {"name": tool_name, "arguments": {id_param: arg_val}},
        )
        payload = _extract_payload(result)
        _assert_write_ack(payload, "场景执行")
        return {"ok": True, "payload": payload}

    def list_lights(self) -> list[dict[str, str]]:
        """只读拉取当前家庭下的照明/开关灯具列表（自动屏蔽门锁、安防、传感器）。"""
        result = self._rpc("tools/call", {"name": "device_base_inquiry", "arguments": {}})
        payload = _extract_payload(result)
        return parse_lights(payload)

    def read_device_status(self, endpoint_id: str) -> dict[str, Any] | None:
        """只读回读单盏灯具当前状态（on_off / brightness / color_temperature）。"""
        clean_id = str(endpoint_id or "").strip()
        if not clean_id:
            return None
        result = self._rpc(
            "tools/call",
            {"name": "device_status_inquiry", "arguments": {"device_ids": [clean_id]}},
        )
        payload = _extract_payload(result)
        return parse_device_status(payload, clean_id)

    def control_light(
        self,
        endpoint_id: str,
        *,
        action: str | None = None,
        brightness: int | None = None,
        color_temperature: int | None = None,
        color: str | None = None,
        verify: bool = True,
        verify_delay_sec: float = 0.35,
    ) -> dict[str, Any]:
        """受控单灯操作（开关/亮度/色温/彩色），绝不自动重试写操作，可选快速状态回读。"""
        clean_id = str(endpoint_id or "").strip()
        if not clean_id:
            raise ValueError("灯具 ID 不能为空")
        norm_act = str(action or "").strip().lower()
        if norm_act and norm_act not in ("on", "off"):
            raise ValueError(f"不支持的开关动作: {norm_act}")

        ops: list[tuple[str, dict[str, Any]]] = []
        if norm_act in ("on", "off"):
            ops.append((
                "开关控制",
                {"device_ids": [clean_id], "attribute": "on_off", "action": norm_act},
            ))
        # 关灯时严禁顺带发亮度/色温/颜色，避免灯被重新点亮
        if norm_act != "off":
            if brightness is not None:
                clamped_b = max(1, min(100, int(brightness)))
                ops.append((
                    "亮度调节",
                    {
                        "device_ids": [clean_id],
                        "attribute": "brightness",
                        "action": "set",
                        "value": str(clamped_b),
                    },
                ))
            if color_temperature is not None:
                clamped_ct = max(2700, min(6500, int(color_temperature)))
                ops.append((
                    "色温调节",
                    {
                        "device_ids": [clean_id],
                        "attribute": "color_temperature",
                        "action": "set",
                        "value": str(clamped_ct),
                    },
                ))
            if color is not None and str(color).strip():
                ops.append((
                    "颜色调节",
                    {
                        "device_ids": [clean_id],
                        "attribute": "color",
                        "action": "set",
                        "value": str(color).strip(),
                    },
                ))
        if not ops:
            raise ValueError("未指定开关、亮度、色温或颜色参数")

        applied: list[str] = []
        for label, arguments in ops:
            result = self._rpc(
                "tools/call",
                {"name": "device_status_control", "arguments": arguments},
            )
            payload = _extract_payload(result)
            _assert_write_ack(payload, label)
            applied.append(label)

        verified_status: dict[str, Any] | None = None
        verify_outcome = "submitted_unconfirmed"
        if verify:
            # Zigbee 灯具状态回传云端通常需 0.6-1.2s：采用两次有限只读回读，避免首读旧缓存误报失败
            delays = (min(0.6, float(verify_delay_sec)), 0.7) if verify_delay_sec > 0 else (0.0,)
            for delay_s in delays:
                if delay_s > 0:
                    time.sleep(delay_s)
                try:
                    verified_status = self.read_device_status(clean_id)
                except Exception:
                    verified_status = None
                if verified_status is None:
                    continue
                if not verified_status.get("online", True):
                    raise ValueError("设备回读显示离线，未能确认执行")
                if norm_act in ("on", "off"):
                    if verified_status.get("power") == norm_act:
                        verify_outcome = "verified"
                        break
                    if verified_status.get("power") in ("on", "off"):
                        verify_outcome = "state_mismatch"
                        continue
                    verify_outcome = "submitted_unconfirmed"
                    break
                if (
                    verified_status.get("brightness") is not None
                    or verified_status.get("color_temperature") is not None
                    or verified_status.get("color") is not None
                ):
                    verify_outcome = "verified"
                break

        return {
            "ok": verify_outcome != "state_mismatch",
            "applied": applied,
            "verify_outcome": verify_outcome,
            "status": verified_status,
        }


_PASSPHRASE_PUNCT_RE = re.compile(r"[\s,，。！!？?、:：;；“”\"'「」()（）-]+")
_PASSPHRASE_PREFIX_RE = re.compile(r"^(?:我的|我们的)?(?:店长)?(?:专属)?(?:开店|闭店|打烊|营业)?(?:口令|密码|暗号)(?:是|为)?")
_CN_DIGIT_MAP = str.maketrans("零〇一二两三四五六七八九幺", "0012234567891")


def _normalize_passphrase(text: str) -> str:
    """归一化语音口令（去标点空白、去“口令是”前缀、统一中英文数字，提升语音核验准确率）。"""
    s = _PASSPHRASE_PUNCT_RE.sub("", str(text or "").strip()).lower()
    s = _PASSPHRASE_PREFIX_RE.sub("", s)
    return s.translate(_CN_DIGIT_MAP)


def _resolve_period_range(period: str, anchor_date: str = "") -> tuple[str, str, str, str]:
    """解析统计周期，返回 (norm_period, label, start_date, end_date)。"""
    norm = str(period or "day").strip().lower()
    if norm not in ("day", "week", "month"):
        norm = "day"
    raw = str(anchor_date or "").strip()[:10]
    try:
        end_dt = datetime.strptime(raw, "%Y-%m-%d") if raw else datetime.now()
    except ValueError:
        end_dt = datetime.now()
    end_str = end_dt.strftime("%Y-%m-%d")
    if norm == "day":
        return "day", "当日", end_str, end_str
    if norm == "week":
        start_str = (end_dt - timedelta(days=6)).strftime("%Y-%m-%d")
        return "week", "近7日周报", start_str, end_str
    start_str = end_dt.replace(day=1).strftime("%Y-%m-%d")
    return "month", "本月汇总", start_str, end_str


def build_period_review(
    storage: Any,
    period: str = "day",
    anchor_date: str = "",
) -> dict[str, Any]:
    """按日 / 周 / 月全量汇总门店接待、留资转化、兴趣商品与缺口词，生成脱敏经营复盘。"""
    norm_period, period_label, start_date, end_date = _resolve_period_range(period, anchor_date)
    sessions_count = 0
    avg_duration_sec = 0.0
    leads_count = 0
    complete = storage is not None
    converted_sessions = None
    unattributed_leads = None
    if storage is not None:
        try:
            if hasattr(storage, "get_period_stats"):
                st = storage.get_period_stats(start_date, end_date) or {}
                converted_sessions = st.get("converted_sessions")
                unattributed_leads = st.get("unattributed_leads")
                sessions_count = int(st.get("sessions_count") or 0)
                avg_duration_sec = float(st.get("avg_duration_sec") or 0.0)
                leads_count = int(st.get("leads_count") or 0)
            elif norm_period == "day" and hasattr(storage, "get_today_stats"):
                st = storage.get_today_stats(end_date) or {}
                sessions_count = int(st.get("sessions_count") or st.get("sessions_today") or 0)
                avg_duration_sec = float(st.get("avg_duration_sec") or 0.0)
                leads_count = int(st.get("leads_count") or st.get("leads_today") or 0)
        except Exception:
            complete = False

    pending_leads: list[dict[str, str]] = []
    notified_count = 0
    lead_total = 0
    if storage is not None:
        try:
            if hasattr(storage, "list_leads_between"):
                lead_rows = storage.list_leads_between(start_date, end_date) or []
            elif norm_period == "day" and hasattr(storage, "list_leads_by_date"):
                lead_rows = storage.list_leads_by_date(end_date) or []
            elif hasattr(storage, "list_recent_leads"):
                lead_rows = storage.list_recent_leads(limit=1000) or []
            else:
                lead_rows = []
            for row in lead_rows:
                created = str(row.get("created_at") or "")
                cday = created[:10]
                if not (start_date <= cday <= end_date):
                    continue
                lead_total += 1
                if row.get("notified"):
                    notified_count += 1
                else:
                    raw_name = str(row.get("visitor_name") or "未留名")
                    # 复制报表只展示受控分类，避免自由文本携带姓名、住址等信息。
                    intent = str(row.get("intent") or "")
                    tag = next((key for key in ("勘测", "测量", "安装", "预约", "售后", "采购", "询价")
                                if key in intent), "到店咨询")
                    pending_leads.append(
                        {
                            "created_at": created[5:16] if len(created) >= 16 else created,
                            "visitor": storage_mod.mask_visitor_name(raw_name),
                            "contact": storage_mod.mask_contact(str(row.get("contact") or "")),
                            "intent": tag,
                        }
                    )
        except Exception:
            complete = False
    if lead_total > leads_count:
        leads_count = lead_total

    # 优先读取不受 300 条滚动上限影响的持久化 daily_product_metrics；若为空则回退聚合 model_traces
    hot_top: list[dict[str, Any]] = []
    missing_top: list[dict[str, Any]] = []
    if storage is not None and hasattr(storage, "get_product_metrics"):
        try:
            hot_rows = storage.get_product_metrics(start_date, end_date, "hot", limit=5) or []
            miss_rows = storage.get_product_metrics(start_date, end_date, "missing", limit=5) or []
            hot_top = [{"name": r["key"], "count": int(r["count"])} for r in hot_rows]
            missing_top = [{"query": r["key"], "count": int(r["count"])} for r in miss_rows]
        except Exception:
            hot_top, missing_top = [], []

    if (not hot_top and not missing_top) and storage is not None and hasattr(storage, "list_model_traces"):
        hot_queries: Counter[str] = Counter()
        missing_queries: Counter[str] = Counter()
        try:
            for tr in storage.list_model_traces(limit=300) or []:
                created = str(tr.get("created_at") or "")
                cday = created[:10]
                if not (start_date <= cday <= end_date):
                    continue
                if str(tr.get("tool_name") or "") != "lookup_catalog":
                    continue
                detail = tr.get("detail") if isinstance(tr.get("detail"), dict) else {}
                query = str(detail.get("query") or "").strip()
                if not query:
                    inp = str(tr.get("input_summary") or "")
                    if inp.startswith("query="):
                        query = inp[6:].strip()
                if not query or query == "(空)":
                    continue
                clean_q = storage_mod.sanitize_trace_text(query, 40)
                flag = str(tr.get("guardrail_flag") or "")
                if flag == "fallback_not_found":
                    missing_queries[clean_q] += 1
                elif flag in ("exact_model_match", "catalog_matched", "ambiguous_match", "fallback_unpriced"):
                    cands = detail.get("top_candidates")
                    if isinstance(cands, list) and cands and isinstance(cands[0], dict) and cands[0].get("name"):
                        label = str(cands[0]["name"]).strip()
                    else:
                        label = clean_q
                    hot_queries[label] += 1
        except Exception:
            pass
        hot_top = [{"name": k, "count": v} for k, v in hot_queries.most_common(5)]
        missing_top = [{"query": k, "count": v} for k, v in missing_queries.most_common(5)]

    # 分子和分母都为接待次数。重复留资、手工录入或跨期留资只计入明细。
    conversion_rate = (
        round(100.0 * converted_sessions / sessions_count, 1)
        if sessions_count and converted_sessions is not None else None
    )
    conversion_text = (f"{conversion_rate}%（{converted_sessions}/{sessions_count} 次接待）"
                       if conversion_rate is not None else "暂无可计算的接待数据")
    date_range_label = end_date if start_date == end_date else f"{start_date} ~ {end_date}"

    plan_hints: list[str] = []
    if pending_leads:
        plan_hints.append(f"优先回访 {len(pending_leads)} 条尚未通知的潜客线索")
    if hot_top:
        plan_hints.append(f"重点备货与陈列高兴趣品「{hot_top[0]['name']}」（累计问询 {hot_top[0]['count']} 次）")
    if missing_top:
        plan_hints.append(f"评估补充选品缺口「{missing_top[0]['query']}」（未命中 {missing_top[0]['count']} 次）")
    if not plan_hints:
        plan_hints.append("请对照回话记录，确认已发起的通知是否需要再次跟进")

    speech_parts = [f"今日共接待 {sessions_count} 位访客，留资 {leads_count} 条"]
    if pending_leads:
        speech_parts.append(f"其中 {len(pending_leads)} 条尚未通知跟进")
    if hot_top:
        speech_parts.append(f"热问最多的是「{hot_top[0]['name']}」（{hot_top[0]['count']} 次）")
    if missing_top:
        speech_parts.append(f"未查到的缺口词有「{missing_top[0]['query']}」")
    speech = "，".join(speech_parts) + "。"

    lines = [
        f"【DeskGreeter 经营复盘（{period_label}）｜{date_range_label}】",
        f"- 接待统计：{sessions_count} 人次（平均接待 {avg_duration_sec}s）",
        f"- 留资统计：{leads_count} 条（已发起通知 {notified_count} 条，尚未通知 {len(pending_leads)} 条）",
        "- 已发起通知不代表已接听或跟进完成，请核对店长回话。",
        f"- 留资转化率：{conversion_text}",
    ]
    if unattributed_leads:
        lines.append(f"- 其中 {unattributed_leads} 条未关联到本期接待，未计入转化率。")
    if pending_leads:
        lines.append("- 待跟进留资（已脱敏）：")
        for item in pending_leads[:5]:
            lines.append(f"  * {item['created_at']} {item['visitor']} {item['contact']}｜{item['intent']}")
    if hot_top:
        lines.append("- 兴趣产品热度 Top 5：" + "、".join(f"{x['name']}({x['count']}次)" for x in hot_top))
    if missing_top:
        lines.append("- 未入库选品缺口 Top 5：" + "、".join(f"{x['query']}({x['count']}次)" for x in missing_top))
    lines.append("- 销售与备货建议：" + "；".join(plan_hints) + "。")

    if not complete:
        speech = "经营数据暂不可用，请稍后重试。"
        lines = [speech]
        plan_hints = []
    return {
        "available": complete,
        "period": norm_period,
        "period_label": period_label,
        "date": end_date,
        "start_date": start_date,
        "end_date": end_date,
        "sessions_today": sessions_count,
        "sessions_count": sessions_count,
        "avg_duration_sec": avg_duration_sec,
        "leads_today": leads_count,
        "leads_count": leads_count,
        "notified_today": notified_count,
        "notified_count": notified_count,
        "pending_leads_count": len(pending_leads),
        "conversion_rate": conversion_rate,
        "converted_sessions": converted_sessions,
        "unattributed_leads": unattributed_leads,
        "pending_leads": pending_leads[:20],
        "hot_queries": hot_top,
        "missing_queries": missing_top,
        "plan_hints": plan_hints,
        "speech": speech,
        "report_text": "\n".join(lines),
    }


def build_daily_review(storage: Any, date_prefix: str = "") -> dict[str, Any]:
    """兼容入口：汇总当日晚间留资盘点。"""
    return build_period_review(storage, period="day", anchor_date=date_prefix)


def _build_close_summary(storage: Any) -> str:
    """闭店时汇总本地 SQLite 今日营业数据，供松果口播。"""
    return build_daily_review(storage)["speech"]


def _build_open_summary(storage: Any) -> str:
    """开店时提示店内当前在售商品数与待处理留资。"""
    if storage is None or not hasattr(storage, "get_today_stats"):
        return ""
    try:
        st = storage.get_today_stats() or {}
        catalog = int(st.get("catalog_enabled") or 0)
        return f"当前在售商品 {catalog} 款。"
    except Exception:
        return ""


def reset_scene_cooldown() -> None:
    """清空门店场景与灯光演示防重冷却记录（供单元测试隔离使用）。"""
    with _scene_cooldown_lock:
        _last_scene_exec.clear()
        _last_demo_exec.clear()


def run_shop_scene(
    storage: Any,
    action: str,
    config_path: str | Path = DEFAULT_AQARA_CONFIG_PATH,
    http_post: HttpPostFn | None = None,
    *,
    source: str = "admin",
    passphrase: str = "",
    cooldown_seconds: float = DEFAULT_SCENE_COOLDOWN_SECONDS,
    confirmed_scene_id: str = "",
) -> dict[str, Any]:
    """松果板只服务一家店。执行期间拒绝重入，避免重复指令或开闭店交错。"""
    if not _scene_execution_lock.acquire(blocking=False):
        return {"ok": False, "action": action, "scene_status": "busy", "shop_status": "",
                "say": "已有门店场景正在处理，本次没有重复执行。"}
    try:
        return _execute_shop_scene(storage, action, config_path, http_post, source,
                                   passphrase, cooldown_seconds, confirmed_scene_id)
    finally:
        _scene_execution_lock.release()


def _execute_shop_scene(storage: Any, action: str, config_path: str | Path,
                        http_post: HttpPostFn | None, source: str, passphrase: str,
                        cooldown_seconds: float, confirmed_scene_id: str) -> dict[str, Any]:
    norm = str(action or "").strip().lower()
    if norm not in ALLOWED_ACTIONS:
        return {
            "ok": False,
            "action": norm,
            "scene_status": "rejected",
            "shop_status": "",
            "say": "仅支持开店营业和闭店下班两种门店场景，已拒绝执行其他操作。",
        }

    label, target_shop_status = _ACTION_LABELS[norm]
    cfg = load_aqara_config(config_path)

    # 触屏二次点击确认直接放行（无需语音口令）；touch_passphrase 保留兼容旧口令单测
    if source == "touch_confirmed":
        pass
    elif source == "touch_passphrase":
        expected_phrase = _normalize_passphrase(str(cfg.get("voice_passphrase") or ""))
        if not expected_phrase:
            return {
                "ok": False,
                "action": norm,
                "scene_status": "passphrase_not_configured",
                "shop_status": "",
                "say": f"请先在管理台店铺设置里配置店长专属口令，再通过屏幕执行{label}。",
            }
        given_phrase = _normalize_passphrase(passphrase)
        if not given_phrase:
            return {
                "ok": False,
                "action": norm,
                "scene_status": "passphrase_required",
                "shop_status": "",
                "say": f"请说出您的店长口令，核验通过后为您执行{label}。",
            }
        if not hmac.compare_digest(given_phrase.encode("utf-8"), expected_phrase.encode("utf-8")):
            return {
                "ok": False,
                "action": norm,
                "scene_status": "passphrase_invalid",
                "shop_status": "",
                "say": f"店长口令不正确，已拒绝执行{label}。",
            }
    elif source == "voice" and not bool(cfg.get("allow_voice_control")):
        return {
            "ok": False,
            "action": norm,
            "scene_status": "confirmation_required",
            "shop_status": "",
            "say": f"为防止误操作，当前未开启语音直控。请在管理台「店铺设置」确认授权后再执行{label}。",
        }

    # 若店长配置了专属触发口令，语音执行前必须核验口令（恒定时间比对，绝不回显）
    expected_phrase = _normalize_passphrase(str(cfg.get("voice_passphrase") or ""))
    if source == "voice" and expected_phrase:
        given_phrase = _normalize_passphrase(passphrase)
        if not given_phrase:
            return {
                "ok": False,
                "action": norm,
                "scene_status": "passphrase_required",
                "shop_status": "",
                "say": f"请先说出您的店长专属口令，我再为您执行{label}。",
            }
        if not hmac.compare_digest(given_phrase.encode("utf-8"), expected_phrase.encode("utf-8")):
            return {
                "ok": False,
                "action": norm,
                "scene_status": "passphrase_invalid",
                "shop_status": "",
                "say": f"口令未通过核验，已拒绝执行{label}。",
            }

    now_mono = time.monotonic()
    with _scene_cooldown_lock:
        last_ts = _last_scene_exec.get(norm)
        if cooldown_seconds > 0 and last_ts is not None and (now_mono - last_ts) < cooldown_seconds:
            return {
                "ok": False,
                "action": norm,
                "scene_status": "cooldown",
                "shop_status": "",
                "say": f"刚刚已执行过{label}操作，请勿在 {int(cooldown_seconds)} 秒内重复触发。",
            }

    scene_id = str(cfg.get("open_scene_id" if norm == "open_shop" else "close_scene_id") or "").strip()
    scene_name = str(cfg.get("open_scene_name" if norm == "open_shop" else "close_scene_name") or "").strip() or label
    mcp_url = str(cfg.get("mcp_url") or "").strip()
    token = str(cfg.get("token") or "").strip()
    enabled = bool(cfg.get("enabled"))

    ready = bool(enabled and mcp_url and token and scene_id)
    if source == "test":
        if not ready:
            return {"ok": False, "scene_status": "unconfigured", "action": norm,
                    "say": "请先启用联动并保存完整场景配置。未更改设备或营业状态。"}
        if confirmed_scene_id != scene_id:
            return {"ok": True, "scene_status": "preview", "scene_id": scene_id, "action": norm,
                    "say": f"将执行已保存的{label}场景「{scene_name}」（{scene_id}），"
                           f"并切换营业状态为{target_shop_status}。这会实际操作设备，确认执行吗？"}

    def save_status() -> bool:
        try:
            if hasattr(storage, "update_settings"):
                storage.update_settings({"shop_status": target_shop_status, "status_label": target_shop_status})
            else:
                storage.set_setting("shop_status", target_shop_status)
                storage.set_setting("status_label", target_shop_status)
            return True
        except Exception:
            return False

    review = build_daily_review(storage) if norm == "close_shop" else None
    summary = review["speech"] if review is not None else _build_open_summary(storage)
    # 电话、顾客意向、未命中检索原文与商品名称均不进入关店的语音工具。
    public_review = None
    if review is not None and source == "voice":
        if review["available"]:
            public_review = {k: review[k] for k in (
                "date", "sessions_today", "leads_today", "notified_today", "pending_leads_count"
            )}
            summary = (f"今日接待 {review['sessions_today']} 人次，留资 {review['leads_today']} 条，"
                       f"其中 {review['pending_leads_count']} 条尚未发起通知。详情请查看管理台。")
        else:
            public_review = {"available": False}
    elif review is not None:
        public_review = review

    if not ready:
        # 保留原有单独切换本地营业状态的能力。管理台预览已在上方无副作用返回。
        if not save_status():
            return {"ok": False, "action": norm, "scene_status": "storage_error", "shop_status": "",
                    "say": "营业状态保存失败，未执行设备联动，请人工核对。"}
        out: dict[str, Any] = {
            "ok": False,
            "action": norm,
            "scene_status": "unconfigured",
            "scene_name": scene_name,
            "shop_status": target_shop_status,
            "say": (
                f"门店状态已切换为{target_shop_status}。{summary}"
                f"但 Aqara {label}场景尚未配置，未能联动控制灯光或安防。"
            ),
        }
        if public_review is not None:
            out["daily_review"] = public_review
        return out

    client = AqaraMcpClient(mcp_url=mcp_url, token=token, http_post=http_post)
    try:
        id_param = str(cfg.get("scene_id_param") or "sceneId")
        value = scene_id
        if id_param in ("name", "sceneName"):
            # 仅名称接口要从同一个家庭中反查唯一名称，绝不能把编号当名称发送。
            available, _, _ = client.list_scenes()
            names = [x["name"] for x in available if x["id"] == scene_id]
            if (len(names) != 1 or names[0] == scene_id
                    or sum(x["name"] == names[0] for x in available) != 1):
                raise ValueError("不能确定唯一场景名称，请重新绑定。")
            value = scene_name = names[0]
        client.run_scene(scene_id=value, tool_name=str(cfg.get("scene_tool_name") or "scene_run"),
                         id_param=id_param)
        with _scene_cooldown_lock:
            _last_scene_exec[norm] = time.monotonic()
    except Exception as exc:
        err_msg = str(exc)
        if token:
            err_msg = err_msg.replace(token, "<redacted>")
        out_err: dict[str, Any] = {
            "ok": False,
            "action": norm,
            "scene_status": "error",
            "scene_name": scene_name,
            "shop_status": "",
            "error": err_msg[:160],
            "say": f"Aqara {label}场景触发失败或未被确认，营业状态未切换。请先核对现场设备。{summary}",
        }
        if public_review is not None:
            out_err["daily_review"] = public_review
        return out_err

    if not save_status():
        return {"ok": False, "action": norm, "scene_status": "executed_status_unsaved", "shop_status": "",
                "say": "场景已返回成功，但营业状态未保存。请人工核对，勿重复执行。"}
    if norm == "open_shop":
        say = f"早上好，已为您启动 Aqara「{scene_name}」场景，门店已进入营业中。"
    else:
        say = f"好的，辛苦了。已为您启动 Aqara「{scene_name}」场景，门店已切换为已打烊，请确认现场灯光与安防状态。{summary}"

    res_ok: dict[str, Any] = {
        "ok": True,
        "action": norm,
        "scene_status": "executed",
        "scene_name": scene_name,
        "shop_status": target_shop_status,
        "say": say,
    }
    if public_review is not None:
        res_ok["daily_review"] = public_review
    return res_ok


_DEMO_STRIP_RE = re.compile(r"[\s,，。！!？?、:：;；“”\"'「」()（）-]+")
_ALL_LIGHT_HINTS = ("所有", "全部", "全屋", "全开", "全关", "都", "整间", "一起", "all")


def _norm_demo_text(text: str) -> str:
    return _DEMO_STRIP_RE.sub("", str(text or "").strip()).lower()


def _strip_scene_suffix(norm_text: str) -> str:
    for suf in ("灯光场景", "灯光模式", "场景模式", "场景", "模式", "灯光", "效果"):
        if norm_text.endswith(suf) and len(norm_text) > len(suf):
            return norm_text[: -len(suf)]
    return norm_text


def _parse_optional_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return int(round(raw))
    m = re.search(r"-?\d+", str(raw).strip())
    return int(m.group(0)) if m else None


_COLOR_MAP: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("粉红", "粉色", "粉光", "玫红", "桃红", "pink", "magenta"), "pink", "粉色"),
    (("红色", "红光", "大红", "正红", "红", "red"), "red", "红色"),
    (("橙色", "橙光", "橘色", "橘红", "橙", "橘", "orange"), "orange", "橙色"),
    (("黄色", "黄光", "金黄", "柠檬黄", "黄", "yellow", "gold"), "yellow", "黄色"),
    (("青色", "青光", "湖蓝", "碧绿", "天青", "青", "cyan", "teal"), "cyan", "青色"),
    (("绿色", "绿光", "翠绿", "草绿", "绿", "green"), "green", "绿色"),
    (("蓝色", "蓝光", "天蓝", "深蓝", "冰蓝", "海蓝", "蓝", "blue"), "blue", "蓝色"),
    (("紫色", "紫光", "薰衣草", "紫罗兰", "紫", "purple", "violet"), "purple", "紫色"),
    (("白色", "纯白", "白", "white"), "white", "白色"),
)
_HEX_COLOR_RE = re.compile(r"^#?[0-9a-fA-F]{6}$")


def _resolve_color(raw: Any) -> tuple[str | None, str]:
    """将中英文颜色名或 #RRGGBB 转换为 Aqara device_status_control(attribute='color') 标准值与中文名。"""
    text = str(raw or "").strip()
    if not text:
        return None, ""
    low = text.lower()
    if _HEX_COLOR_RE.match(low):
        hex_val = low if low.startswith("#") else f"#{low}"
        return hex_val.upper(), hex_val.upper()
    for aliases, wire, label in _COLOR_MAP:
        if any(a in low for a in aliases):
            return wire, label
    return None, ""


def _resolve_color_temp(raw: Any) -> int | None:
    """支持直接传开尔文数（2700..6500）或自然口语色温词（暖光/自然光/白光）。"""
    val = _parse_optional_int(raw)
    if val is not None:
        return max(2700, min(6500, val))
    text = str(raw or "").strip().lower()
    if not text:
        return None
    if any(k in text for k in ("很暖", "极暖", "氛围", "烛光", "2700")):
        return 2700
    if any(k in text for k in ("暖", "黄", "温馨", "warm")):
        return 3000
    if any(k in text for k in ("自然", "中性", "柔和", "舒适", "neutral")):
        return 4000
    if any(k in text for k in ("白", "冷", "明亮", "办公", "清亮", "cool", "daylight")):
        return 5700
    return None


def _match_demo_scene(target: str, demo_scenes: list[dict[str, str]]) -> tuple[dict[str, str] | None, list[dict[str, str]]]:
    """在已授权演示场景白名单内匹配目标场景，避免误触发未授权或歧义场景。"""
    raw = str(target or "").strip()
    if not raw or not demo_scenes:
        return None, []
    norm = _norm_demo_text(raw)
    core = _strip_scene_suffix(norm)

    # 1. ID 或全称精准匹配
    for sc in demo_scenes:
        sid = str(sc.get("id") or "").strip()
        sname = _norm_demo_text(sc.get("name") or "")
        if raw == sid or norm == sname or (core and core == _strip_scene_suffix(sname)):
            return sc, [sc]

    # 2. 包含匹配（仅唯一命中才放行，多命中返回歧义列表追问）
    hits: list[dict[str, str]] = []
    for sc in demo_scenes:
        sname = _norm_demo_text(sc.get("name") or "")
        score_name = _strip_scene_suffix(sname)
        if (core and (core in sname or sname in core or core in score_name or score_name in core)) or (
            norm and (norm in sname or sname in norm)
        ):
            hits.append(sc)
    if len(hits) == 1:
        return hits[0], hits
    return None, hits


def _match_demo_lights(
    target: str,
    demo_lights: list[dict[str, str]],
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """在已授权单灯白名单内匹配目标灯具，支持指定单灯或某房间/全部白名单灯具。

    返回 (matched_lights, ambiguous_candidates)。
    """
    raw = str(target or "").strip()
    if not demo_lights:
        return [], []
    norm = _norm_demo_text(raw)
    if not norm:
        if len(demo_lights) == 1:
            return [demo_lights[0]], []
        return [], list(demo_lights)

    wants_all = any(h in norm for h in _ALL_LIGHT_HINTS)

    # 1. 房间集合识别（例如「客厅所有灯」「客厅的灯」「客厅灯」）
    rooms = {_norm_demo_text(it.get("room") or ""): str(it.get("room") or "") for it in demo_lights if it.get("room")}
    matched_room_lights: list[dict[str, str]] = []
    for r_norm in rooms:
        if r_norm and r_norm in norm:
            matched_room_lights = [it for it in demo_lights if _norm_demo_text(it.get("room") or "") == r_norm]
            # 若明确说「某房间所有灯」或只说了「某房间/某房间灯/某房间的灯」，直接操作该房间全部已授权灯
            rem = norm.replace(r_norm, "")
            if wants_all or rem in ("", "灯", "的灯", "灯光", "灯具", "的灯光", "的灯具", "照明"):
                return matched_room_lights, []
            break

    # 2. 全体白名单灯具（例如「所有灯」「全部灯」「全关」「全部打开」）
    if wants_all and norm in (
        "所有灯", "全部灯", "所有灯光", "全部灯光", "所有灯具", "全部灯具",
        "所有的灯", "全部的灯", "全屋灯", "全屋灯光", "全开", "全关", "全部", "所有", "all",
    ):
        return list(demo_lights), []

    pool = matched_room_lights or demo_lights

    # 3. 精准匹配（ID、灯名、房间+灯名）
    for lt in pool:
        lid = str(lt.get("id") or "").strip()
        lname = _norm_demo_text(lt.get("name") or "")
        lroom = _norm_demo_text(lt.get("room") or "")
        full_name = f"{lroom}{lname}"
        if raw == lid or norm in (lname, full_name):
            return [lt], []

    # 4. 包含匹配（支持去房间前缀后按关键词匹配，如「射灯」「灯带」「主灯」）
    query_core = norm
    for r_norm in rooms:
        if r_norm and query_core.startswith(r_norm) and len(query_core) > len(r_norm):
            query_core = query_core[len(r_norm):]
            break
    query_core = query_core.lstrip("的")

    hits: list[dict[str, str]] = []
    for lt in pool:
        lname = _norm_demo_text(lt.get("name") or "")
        lroom = _norm_demo_text(lt.get("room") or "")
        full_name = f"{lroom}{lname}"
        if (
            (query_core and (query_core in lname or lname in query_core or query_core in full_name))
            or (norm in full_name)
        ):
            hits.append(lt)

    if len(hits) == 1:
        return hits, []
    if len(hits) > 1 and wants_all:
        return hits, []
    return [], hits


def _format_demo_catalog_speech(
    demo_scenes: list[dict[str, str]],
    demo_lights: list[dict[str, str]],
) -> str:
    """生成简短自然的口播引导语，帮助全双工模型直接追问顾客想看哪盏灯或哪种场景。"""
    parts: list[str] = []
    if demo_scenes:
        scene_names = "、".join(str(x.get("name") or "") for x in demo_scenes[:6] if x.get("name"))
        if len(demo_scenes) > 6:
            scene_names += f"等 {len(demo_scenes)} 个场景"
        parts.append(f"灯光场景有：{scene_names}")
    if demo_lights:
        light_names = "、".join(
            (f"{x['room']}{x['name']}" if x.get("room") and x["room"] not in str(x.get("name") or "") else str(x.get("name") or ""))
            for x in demo_lights[:6]
            if x.get("name")
        )
        if len(demo_lights) > 6:
            light_names += f"等 {len(demo_lights)} 盏灯"
        parts.append(f"单灯可以单独调节开关、亮度和色温，包括：{light_names}")
    if not parts:
        return "目前还没有绑定可演示的灯光场景或灯具，请店长先在管理台勾选授权后再试。"
    return "目前可以为您实时演示：" + "；".join(parts) + "。请问您想先体验哪一盏灯，或者切换哪种灯光效果？"


def control_demo_lighting(
    action: str,
    target: str = "",
    *,
    brightness: Any = None,
    color_temperature: Any = None,
    color: Any = None,
    config_path: str | Path = DEFAULT_AQARA_CONFIG_PATH,
    http_post: HttpPostFn | None = None,
    cooldown_seconds: float = DEFAULT_DEMO_COOLDOWN_SECONDS,
    verify: bool = False,
) -> dict[str, Any]:
    """全双工语音实时灯光演示控制入口（严格白名单：演示场景 + 指定单灯开关/亮度/色温/彩色）。

    说明：实测部分 Aqara Zigbee 灯带（如臻彩光驱动模块 H1）在云端 device_status_inquiry
    存在分钟级状态缓存滞后，因此实时演示默认以 device_status_control 严格成功回执为准
    （verify=False），既避免已关灯被旧缓存误报失败，又将控灯响应缩短至 ~0.35s。
    """
    norm_action = str(action or "").strip().lower()
    if norm_action not in ALLOWED_DEMO_ACTIONS:
        return {
            "ok": False,
            "action": norm_action,
            "demo_status": "rejected",
            "say": "仅支持查询可演示灯光、切换已授权灯光场景，以及控制白名单单灯的开关、亮度和色温。",
        }

    cfg = load_aqara_config(config_path)
    demo_scenes = list(cfg.get("demo_scenes") or [])
    demo_lights = list(cfg.get("demo_lights") or [])

    if not bool(cfg.get("demo_lighting_enabled")):
        return {
            "ok": False,
            "action": norm_action,
            "demo_status": "disabled",
            "scenes": [x["name"] for x in demo_scenes],
            "lights": [x["name"] for x in demo_lights],
            "say": "当前门店暂未开启实时语音灯光演示，请先在管理台勾选启用展厅灯光演示并保存授权列表。",
        }

    if norm_action == "list":
        say = _format_demo_catalog_speech(demo_scenes, demo_lights)
        return {
            "ok": bool(demo_scenes or demo_lights),
            "action": "list",
            "demo_status": "ready" if (demo_scenes or demo_lights) else "unconfigured",
            "scenes": [x["name"] for x in demo_scenes],
            "lights": [
                {"name": x["name"], "room": x.get("room", "")}
                for x in demo_lights
            ],
            "say": say,
        }

    mcp_url = str(cfg.get("mcp_url") or "").strip()
    token = str(cfg.get("token") or "").strip()
    if not mcp_url or not token:
        return {
            "ok": False,
            "action": norm_action,
            "demo_status": "unconfigured",
            "say": "Aqara MCP 地址或 Token 尚未配置，暂时无法实时控制灯光。",
        }

    if not _demo_execution_lock.acquire(blocking=False):
        return {
            "ok": False,
            "action": norm_action,
            "demo_status": "busy",
            "say": "上一条灯光指令还在执行中，请稍等一秒再试。",
        }

    try:
        # 0. 只读查询授权灯具实时状态（杜绝模型凭记忆猜灯开着还是关着）
        if norm_action == "status":
            if not demo_lights:
                return {
                    "ok": False,
                    "action": "status",
                    "demo_status": "unconfigured",
                    "say": "管理台尚未勾选可查询的灯具。",
                }
            if not str(target or "").strip():
                query_lights = list(demo_lights)
            else:
                query_lights, ambiguous = _match_demo_lights(target, demo_lights)
                if not query_lights:
                    if ambiguous:
                        names = "、".join(x["name"] for x in ambiguous[:6])
                        return {
                            "ok": False,
                            "action": "status",
                            "demo_status": "ambiguous",
                            "candidates": [x["name"] for x in ambiguous[:6]],
                            "say": f"您想查哪一盏灯的状态？可选：{names}。",
                        }
                    avail = "、".join(x["name"] for x in demo_lights[:6])
                    return {
                        "ok": False,
                        "action": "status",
                        "demo_status": "not_authorized",
                        "say": f"未在授权灯具里找到「{target}」，可查询：{avail}。",
                    }
            client = AqaraMcpClient(mcp_url=mcp_url, token=token, http_post=http_post)
            items_out: list[dict[str, Any]] = []
            parts_say: list[str] = []
            for lt in query_lights[:8]:
                try:
                    st = client.read_device_status(lt["id"])
                except Exception as exc:
                    err_msg = str(exc).replace(token, "<redacted>") if token else str(exc)
                    if "401" in err_msg:
                        return {
                            "ok": False,
                            "action": "status",
                            "demo_status": "error",
                            "error": err_msg[:160],
                            "say": "Aqara 授权 Token 已过期，暂时无法查询灯光状态。",
                        }
                    st = None
                if st is None:
                    items_out.append({"name": lt["name"], "status": "unknown"})
                    parts_say.append(f"{lt['name']}状态暂不可查")
                elif not st.get("online", True):
                    items_out.append({"name": lt["name"], "online": False})
                    parts_say.append(f"{lt['name']}当前离线")
                else:
                    pw = st.get("power")
                    pw_cn = "开着" if pw == "on" else ("关着" if pw == "off" else "状态未知")
                    detail_bits: list[str] = [pw_cn]
                    if pw == "on":
                        if st.get("color"):
                            detail_bits.append(str(st["color"]))
                        if st.get("brightness") is not None:
                            detail_bits.append(f"亮度{st['brightness']}%")
                    items_out.append({
                        "name": lt["name"],
                        "online": True,
                        "power": pw,
                        "brightness": st.get("brightness"),
                        "color": st.get("color"),
                        "color_temperature": st.get("color_temperature"),
                    })
                    parts_say.append(f"{lt['name']}{'，'.join(detail_bits)}")
            return {
                "ok": True,
                "action": "status",
                "demo_status": "queried",
                "lights": items_out,
                "say": "；".join(parts_say) + "。",
            }

        # 1. 白名单演示场景控制
        if norm_action == "scene":
            if not demo_scenes:
                return {
                    "ok": False,
                    "action": "scene",
                    "demo_status": "unconfigured",
                    "say": "管理台尚未勾选任何可演示的灯光场景，请先在管理台添加场景白名单。",
                }
            matched, candidates = _match_demo_scene(target, demo_scenes)
            if matched is None:
                if candidates:
                    opts = "、".join(c["name"] for c in candidates[:5])
                    return {
                        "ok": False,
                        "action": "scene",
                        "demo_status": "ambiguous",
                        "candidates": [c["name"] for c in candidates[:5]],
                        "say": f"找到多个相近的灯光场景：{opts}，请问您想切换到哪一个？",
                    }
                avail = "、".join(s["name"] for s in demo_scenes[:6])
                return {
                    "ok": False,
                    "action": "scene",
                    "demo_status": "not_authorized",
                    "scenes": [s["name"] for s in demo_scenes],
                    "say": f"未在授权演示列表找到「{target or '该场景'}」。目前可演示的灯光场景有：{avail}，您想试试哪一个？",
                }

            cd_key = f"scene:{matched['id']}"
            now_mono = time.monotonic()
            with _scene_cooldown_lock:
                last_ts = _last_demo_exec.get(cd_key)
                if cooldown_seconds > 0 and last_ts is not None and (now_mono - last_ts) < cooldown_seconds:
                    return {
                        "ok": True,
                        "action": "scene",
                        "demo_status": "cooldown",
                        "scene_name": matched["name"],
                        "say": f"刚刚已经为您切到「{matched['name']}」场景了，您看现在的效果怎么样？",
                    }

            client = AqaraMcpClient(mcp_url=mcp_url, token=token, http_post=http_post)
            id_param = str(cfg.get("scene_id_param") or "scene_ids")
            tool_name = str(cfg.get("scene_tool_name") or "scene_run")
            try:
                value = matched["name"] if id_param in ("name", "sceneName") else matched["id"]
                client.run_scene(scene_id=value, tool_name=tool_name, id_param=id_param)
                with _scene_cooldown_lock:
                    _last_demo_exec[cd_key] = time.monotonic()
            except Exception as exc:
                err_msg = str(exc).replace(token, "<redacted>") if token else str(exc)
                if "401" in err_msg:
                    say = f"Aqara 授权 Token 已过期，未能切换「{matched['name']}」场景，请店长在管理台更新 Token 后再试。"
                else:
                    say = f"切换「{matched['name']}」灯光场景失败，暂时未收到设备成功确认，请稍后再试。"
                return {
                    "ok": False,
                    "action": "scene",
                    "demo_status": "error",
                    "scene_name": matched["name"],
                    "error": err_msg[:160],
                    "say": say,
                }

            return {
                "ok": True,
                "action": "scene",
                "demo_status": "executed",
                "scene_name": matched["name"],
                "say": f"已切到「{matched['name']}」。",
            }

        # 2. 白名单单灯控制（开关 / 亮度 / 色温）
        if not demo_lights:
            return {
                "ok": False,
                "action": norm_action,
                "demo_status": "unconfigured",
                "say": "管理台尚未勾选任何可演示的灯具，请先拉取设备并授权展厅灯具。",
            }

        bri_val = _parse_optional_int(brightness)
        if bri_val is not None:
            bri_val = max(1, min(100, bri_val))
        ct_val = _resolve_color_temp(color_temperature)
        color_wire, color_label = _resolve_color(color)
        # 若用户明确调彩色（如红色/蓝色），忽略同时传入的色温，防止色温覆盖刚调好的彩色
        if color_wire is not None:
            ct_val = None

        if norm_action == "light_adjust" and bri_val is None and ct_val is None and color_wire is None:
            return {
                "ok": False,
                "action": norm_action,
                "demo_status": "clarify",
                "say": "请问您想调亮度、色温，还是切换什么颜色呢？",
            }

        targets, ambiguous = _match_demo_lights(target, demo_lights)
        if not targets:
            if ambiguous:
                names = "、".join(
                    (f"{x['room']}{x['name']}" if x.get("room") and x["room"] not in x["name"] else x["name"])
                    for x in ambiguous[:6]
                )
                return {
                    "ok": False,
                    "action": norm_action,
                    "demo_status": "ambiguous",
                    "candidates": [x["name"] for x in ambiguous[:6]],
                    "say": f"您想控制哪一盏灯呢？可选的有：{names}，也可以直接说“全部灯”。",
                }
            avail = "、".join(x["name"] for x in demo_lights[:6])
            return {
                "ok": False,
                "action": norm_action,
                "demo_status": "not_authorized",
                "lights": [x["name"] for x in demo_lights],
                "say": f"未在授权灯具里找到「{target or '该灯具'}」。目前可演示的灯有：{avail}，您想控制哪一盏？",
            }

        power_act: str | None = (
            "on" if norm_action == "light_on"
            else ("off" if norm_action == "light_off" else None)
        )
        # 调亮度/色温/颜色时只下发调参，若关灯则清除附加调节项
        if power_act == "off":
            bri_val = None
            ct_val = None
            color_wire = None
            color_label = ""

        target_ids_key = ",".join(x["id"] for x in targets)
        cd_key = f"{norm_action}:{target_ids_key}:{bri_val}:{ct_val}:{color_wire}"
        now_mono = time.monotonic()
        with _scene_cooldown_lock:
            last_ts = _last_demo_exec.get(cd_key)
            if cooldown_seconds > 0 and last_ts is not None and (now_mono - last_ts) < cooldown_seconds:
                return {
                    "ok": True,
                    "action": norm_action,
                    "demo_status": "cooldown",
                    "targets": [x["name"] for x in targets],
                    "say": "刚才已经按您的要求调好这组灯光了，您看效果怎么样？",
                }

        client = AqaraMcpClient(mcp_url=mcp_url, token=token, http_post=http_post)
        # 批量多灯时跳过逐灯 sleep 回读以保持全双工实时响应（单灯保留 0.35s 快速回读）
        do_verify = bool(verify and len(targets) == 1)
        succeeded: list[str] = []
        failed: list[str] = []
        first_err = ""

        for lt in targets:
            try:
                res = client.control_light(
                    lt["id"],
                    action=power_act,
                    brightness=bri_val,
                    color_temperature=ct_val,
                    color=color_wire,
                    verify=do_verify,
                    verify_delay_sec=0.5 if http_post is None else 0.0,
                )
                if res.get("ok"):
                    succeeded.append(lt["name"])
                else:
                    failed.append(lt["name"])
                    if not first_err:
                        first_err = "回读显示设备状态与预期不一致"
            except Exception as exc:
                failed.append(lt["name"])
                if not first_err:
                    err_s = str(exc)
                    first_err = err_s.replace(token, "<redacted>") if token else err_s

        if succeeded:
            with _scene_cooldown_lock:
                _last_demo_exec[cd_key] = time.monotonic()

        desc_bits: list[str] = []
        if power_act == "on":
            desc_bits.append("打开")
        elif power_act == "off":
            desc_bits.append("关闭")
        if bri_val is not None:
            desc_bits.append(f"亮度调到 {bri_val}%")
        if color_label:
            desc_bits.append(f"调成{color_label}")
        elif ct_val is not None:
            ct_word = "暖光" if ct_val <= 3300 else ("自然光" if ct_val <= 4600 else "白光")
            desc_bits.append(f"调成{ct_word}")
        op_text = "并".join(desc_bits) if desc_bits else "调整"

        if succeeded and not failed:
            who = succeeded[0] if len(succeeded) == 1 else f"{len(succeeded)} 盏灯"
            return {
                "ok": True,
                "action": norm_action,
                "demo_status": "executed",
                "succeeded": succeeded,
                "failed": [],
                "say": f"{who}已{op_text}。",
            }
        if succeeded and failed:
            return {
                "ok": True,
                "action": norm_action,
                "demo_status": "partial",
                "succeeded": succeeded,
                "failed": failed,
                "error": first_err[:160],
                "say": f"已完成 {len(succeeded)} 盏灯（{'、'.join(succeeded[:3])}）的{op_text}，但「{'、'.join(failed[:3])}」暂时未响应确认。",
            }

        if "401" in first_err:
            say = "Aqara 授权 Token 已过期，暂时无法控制灯光，请店长在管理台更新 Token 后再试。"
        else:
            say = f"抱歉，灯光{op_text}未能成功收到设备确认，请稍后再试。"
        return {
            "ok": False,
            "action": norm_action,
            "demo_status": "error",
            "succeeded": [],
            "failed": failed,
            "error": first_err[:160],
            "say": say,
        }
    finally:
        _demo_execution_lock.release()
