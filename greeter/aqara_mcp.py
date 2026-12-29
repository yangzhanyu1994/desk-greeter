"""Aqara 官方 Streamable HTTP MCP 门店场景联动模块（纯标准库，零第三方依赖）。

安全边界：
1. 仅支持店长在管理台显式绑定的两个白名单场景：
   - open_shop：开店营业（例如开启门店灯光/窗帘，切为「营业中」）
   - close_shop：闭店下班（例如关闭全屋灯光、摄像头安防就位，切为「已打烊」并输出今日复盘摘要）
2. 禁止任意设备控制、禁止自动重试写操作、禁止将 Bearer Token 写入日志/响应/Git。
3. 严格区分「场景已触发」「未配置未触发」「调用失败」，严禁在未执行或失败时谎称已关灯或安防已就位。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

DEFAULT_AQARA_CONFIG_PATH = Path(__file__).resolve().parent.parent / "data" / "aqara_mcp.json"
DEFAULT_TIMEOUT_SECONDS = 12.0
ALLOWED_ACTIONS = ("open_shop", "close_shop")

_ACTION_LABELS = {
    "open_shop": ("开店营业", "营业中"),
    "close_shop": ("闭店下班", "已打烊"),
}

HttpPostFn = Callable[[str, bytes, dict[str, str], float], tuple[int, str]]


def _default_http_post(
    url: str,
    body: bytes,
    headers: dict[str, str],
    timeout_seconds: float,
) -> tuple[int, str]:
    """使用标准库 urllib 发送 MCP JSON-RPC POST 请求，禁止自动跟随异常重定向泄露令牌。"""
    req = urllib.request.Request(url=url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read().decode("utf-8", errors="replace")
            return int(status), raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return int(exc.code), raw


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


def load_aqara_config(config_path: str | Path = DEFAULT_AQARA_CONFIG_PATH) -> dict[str, Any]:
    """读取板端私有 Aqara MCP 配置文件，缺失时返回空默认结构。"""
    path = Path(config_path)
    default = {
        "enabled": False,
        "mcp_url": "",
        "token": "",
        "open_scene_id": "",
        "open_scene_name": "",
        "close_scene_id": "",
        "close_scene_name": "",
        "scene_tool_name": "scene_run",
        "scene_id_param": "sceneId",
    }
    if not path.is_file():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            default.update(data)
    except Exception:
        pass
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
        "mcp_url_masked": _mask_endpoint(str(cfg.get("mcp_url") or "")),
        "has_mcp_url": bool(str(cfg.get("mcp_url") or "").strip()),
        "has_token": bool(str(cfg.get("token") or "").strip()),
        "open_scene_id": str(cfg.get("open_scene_id") or ""),
        "open_scene_name": str(cfg.get("open_scene_name") or ""),
        "close_scene_id": str(cfg.get("close_scene_id") or ""),
        "close_scene_name": str(cfg.get("close_scene_name") or ""),
        "scene_tool_name": str(cfg.get("scene_tool_name") or "scene_run"),
        "scene_id_param": str(cfg.get("scene_id_param") or "sceneId"),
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


def _extract_payload(result: dict[str, Any]) -> Any:
    """从 MCP result 中提取 structuredContent 或 content[].text 中的 JSON 负载。"""
    if result.get("structuredContent") is not None:
        return result["structuredContent"]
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
                id_idx = next((i for i, h in enumerate(headers) if "id" in h), None)
                name_idx = next((i for i, h in enumerate(headers) if "name" in h or "名" in h), None)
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


class AqaraMcpClient:
    """轻量零依赖 Aqara Streamable HTTP MCP 客户端（仅暴露场景发现与白名单执行）。"""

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
        self._http_post = http_post or _default_http_post

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.mcp_url or not self.token:
            raise ValueError("Aqara MCP 地址或 Token 未配置")
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            payload["params"] = params
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self.token}",
        }
        status, raw = self._http_post(self.mcp_url, body, headers, self.timeout_seconds)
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
                    for candidate in ("sceneId", "scene_id", "id", "scene", "sceneName", "name"):
                        if candidate in props:
                            return name, candidate
                return name, "sceneId"
        return "scene_run", "sceneId"

    def list_scenes(self) -> tuple[list[dict[str, str]], str, str]:
        """只读拉取 Aqara 门店场景列表，并顺便探查 scene_run 入参名。"""
        tool_name, id_param = "scene_run", "sceneId"
        try:
            tool_name, id_param = self.discover_scene_run_schema()
        except Exception:
            pass
        result = self._rpc("tools/call", {"name": "scene_base_inquiry", "arguments": {}})
        payload = _extract_payload(result)
        return parse_scenes(payload), tool_name, id_param

    def run_scene(self, scene_id: str, tool_name: str = "scene_run", id_param: str = "sceneId") -> dict[str, Any]:
        """执行指定白名单场景，不自动重试写操作，避免重复开关灯。"""
        clean_id = str(scene_id or "").strip()
        if not clean_id:
            raise ValueError("场景 ID 不能为空")
        if tool_name not in ("scene_run", "run_scene"):
            raise ValueError("不允许调用非场景白名单工具")
        result = self._rpc(
            "tools/call",
            {"name": tool_name, "arguments": {id_param: clean_id}},
        )
        payload = _extract_payload(result)
        if isinstance(payload, dict):
            code = payload.get("code")
            if code is not None and str(code) not in ("0", "200"):
                raise ValueError(f"Aqara 场景执行返回错误码: {code}")
            if payload.get("ok") is False:
                raise ValueError("Aqara 场景执行被服务端拒绝")
        return {"ok": True, "payload": payload}


def _build_close_summary(storage: Any) -> str:
    """闭店时汇总本地 SQLite 今日营业数据，供松果口播。"""
    if storage is None or not hasattr(storage, "get_today_stats"):
        return ""
    try:
        st = storage.get_today_stats() or {}
        sessions = int(st.get("sessions_count") or st.get("sessions_today") or 0)
        leads = int(st.get("leads_count") or st.get("leads_today") or 0)
        return f"今日共接待 {sessions} 位访客，留资 {leads} 条。"
    except Exception:
        return ""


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


def run_shop_scene(
    storage: Any,
    action: str,
    config_path: str | Path = DEFAULT_AQARA_CONFIG_PATH,
    http_post: HttpPostFn | None = None,
) -> dict[str, Any]:
    """执行受控门店场景（open_shop / close_shop）并同步店铺营业状态。"""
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
    scene_id = str(cfg.get("open_scene_id" if norm == "open_shop" else "close_scene_id") or "").strip()
    scene_name = str(cfg.get("open_scene_name" if norm == "open_shop" else "close_scene_name") or "").strip() or label
    mcp_url = str(cfg.get("mcp_url") or "").strip()
    token = str(cfg.get("token") or "").strip()
    enabled = bool(cfg.get("enabled"))

    # 先同步本地店铺营业状态（即使 Aqara 未配置也能切营业/打烊状态）
    if storage is not None and hasattr(storage, "set_setting"):
        try:
            storage.set_setting("shop_status", target_shop_status)
        except Exception:
            pass

    summary = _build_close_summary(storage) if norm == "close_shop" else _build_open_summary(storage)

    if not enabled or not mcp_url or not token or not scene_id:
        return {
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

    client = AqaraMcpClient(mcp_url=mcp_url, token=token, http_post=http_post)
    try:
        client.run_scene(
            scene_id=scene_id,
            tool_name=str(cfg.get("scene_tool_name") or "scene_run"),
            id_param=str(cfg.get("scene_id_param") or "sceneId"),
        )
    except Exception as exc:
        err_msg = str(exc)
        if token:
            err_msg = err_msg.replace(token, "<redacted>")
        return {
            "ok": False,
            "action": norm,
            "scene_status": "error",
            "scene_name": scene_name,
            "shop_status": target_shop_status,
            "error": err_msg[:160],
            "say": (
                f"门店状态已切换为{target_shop_status}。{summary}"
                f"但 Aqara {label}场景触发失败，请手动检查灯光与摄像头安防。"
            ),
        }

    if norm == "open_shop":
        say = f"早上好，已为您启动 Aqara「{scene_name}」场景，门店已进入营业中。{summary}"
    else:
        say = f"好的，辛苦了。已为您启动 Aqara「{scene_name}」场景，正在关闭全屋灯光并开启摄像头安防，门店已打烊。{summary}"

    return {
        "ok": True,
        "action": norm,
        "scene_status": "executed",
        "scene_name": scene_name,
        "shop_status": target_shop_status,
        "say": say,
    }
