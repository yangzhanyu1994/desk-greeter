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
ALLOWED_ACTIONS = ("open_shop", "close_shop")

_ACTION_LABELS = {
    "open_shop": ("开店营业", "营业中"),
    "close_shop": ("闭店下班", "已打烊"),
}
_scene_cooldown_lock = threading.Lock()
_scene_execution_lock = threading.Lock()
_last_scene_exec: dict[str, float] = {}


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


def load_aqara_config(config_path: str | Path = DEFAULT_AQARA_CONFIG_PATH) -> dict[str, Any]:
    """读取板端私有 Aqara MCP 配置文件，缺失时返回空默认结构。"""
    path = Path(config_path)
    default = {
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
    if "allow_voice_control" in updates:
        current["allow_voice_control"] = bool(updates.get("allow_voice_control"))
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
        if not payload:
            raise ValueError("Aqara 场景执行未返回明确回执")
        if isinstance(payload, dict):
            # 兼容 Aqara 官方 structuredContent.result 嵌套回执
            inner = payload.get("result") if isinstance(payload.get("result"), dict) else payload
            if "raw_text" in inner:
                raw_t = str(inner.get("raw_text") or "").strip().lower()
                if any(bad in raw_t for bad in ("offline", "fail", "error", "离线", "失败", "拒绝", "超时", "未执行")):
                    raise ValueError(f"Aqara 场景执行返回异常文本: {raw_t[:80]}")
                if not any(good in raw_t for good in ("success", "ok", "executed", "已执行", "成功")):
                    raise ValueError("Aqara 场景执行未确认成功")
                return {"ok": True, "payload": payload}
            code = inner.get("code")
            if code is not None and str(code) not in ("0", "200"):
                raise ValueError(f"Aqara 场景执行返回错误码: {code}")
            if inner.get("ok") is False or inner.get("success") is False:
                raise ValueError("Aqara 场景执行被服务端拒绝")
            st = str(inner.get("status") or "").strip().lower()
            if st and st not in ("ok", "success", "executed", "done"):
                raise ValueError(f"Aqara 场景执行状态异常: {st}")
            msg_l = str(inner.get("message") or "").strip().lower()
            if any(bad in msg_l for bad in ("error", "fail", "offline", "失败", "离线", "拒绝")):
                raise ValueError(f"Aqara 场景执行返回异常: {msg_l[:80]}")
            has_ok_signal = (
                (code is not None and str(code) in ("0", "200"))
                or inner.get("ok") is True
                or inner.get("success") is True
                or st in ("ok", "success", "executed", "done")
                or any(good in msg_l for good in ("success", "succeeded", "ok", "成功", "已执行"))
            )
            if not has_ok_signal:
                raise ValueError("Aqara 场景执行缺少明确成功回执")
            return {"ok": True, "payload": payload}
        raise ValueError("Aqara 场景执行回执格式异常")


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
    """清空门店场景防重冷却记录（供单元测试隔离使用）。"""
    with _scene_cooldown_lock:
        _last_scene_exec.clear()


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
        say = f"早上好，已为您启动 Aqara「{scene_name}」场景，门店已进入营业中。{summary}"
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
