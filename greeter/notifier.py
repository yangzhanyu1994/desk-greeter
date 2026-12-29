"""DeskGreeter 多通道老板通知模块。

支持飞书 (feishu)、企业微信 (wecom)、钉钉 (dingtalk)、PushPlus 微信推送 (pushplus)、
Server酱微信推送 (serverchan) 与通用 HTTP Webhook (webhook)。
内置 60 秒同类事件防刷屏限流，并对所有日志/报错中的 Webhook URL 与令牌做脱敏处理。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from greeter import owner_reply

SUPPORTED_CHANNELS = (
    "feishu",
    "wecom",
    "dingtalk",
    "pushplus",
    "serverchan",
    "webhook",
    "agenthand",
)
PUSHPLUS_ENDPOINT = "https://www.pushplus.plus/send"
SERVERCHAN_URL_TEMPLATE = "https://sctapi.ftqq.com/{key}.send"
DEFAULT_AGENTHAND_AUTH_PATH = Path(__file__).resolve().parent.parent / "data" / "agenthand_auth.json"
DEFAULT_COOLDOWN_SECONDS = 60.0
DEFAULT_TIMEOUT_SECONDS = 8.0

HttpSender = Callable[[str, dict[str, Any], float], tuple[int, str]]
AuthHttpSender = Callable[[str, bytes, dict[str, str], float], tuple[int, str]]


def mask_webhook_url(url: str) -> str:
    """脱敏 Webhook URL 或推送令牌，绝不在返回值或报错中泄露完整密钥/令牌/尾号。"""
    raw = (url or "").strip()
    if not raw:
        return "<empty>"
    if "://" not in raw:
        return "<redacted>"
    try:
        parsed = urllib.parse.urlsplit(raw)
        if not parsed.scheme or not parsed.netloc:
            return "<invalid-url>"
        return f"{parsed.scheme}://{parsed.netloc}/***"
    except Exception:
        return "<redacted>"


def _sanitize_error_text(text: str, raw_url: str) -> str:
    """从异常信息中移除可能泄露的原始 Webhook URL 与查询串。"""
    cleaned = str(text or "").strip()
    if raw_url:
        cleaned = cleaned.replace(raw_url, mask_webhook_url(raw_url))
        parsed = urllib.parse.urlsplit(raw_url)
        if parsed.query:
            cleaned = cleaned.replace(parsed.query, "***")
        if parsed.path and len(parsed.path) > 4:
            cleaned = cleaned.replace(parsed.path, "/***")
    return cleaned[:240]


def _default_http_sender(
    url: str,
    payload: dict[str, Any],
    timeout_seconds: float,
) -> tuple[int, str]:
    """使用标准库 urllib 发送 JSON POST 请求。"""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url=url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
        status = getattr(resp, "status", 200)
        raw_text = resp.read().decode("utf-8", errors="replace")
        return int(status), raw_text


def _default_auth_http_sender(
    url: str,
    body: bytes,
    headers: dict[str, str],
    timeout_seconds: float,
) -> tuple[int, str]:
    """使用标准库 urllib 发送带自定义请求头的 POST 请求（供 AgentHand OAuth/MCP 使用）。"""
    req = urllib.request.Request(url=url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            status = getattr(resp, "status", 200)
            raw_text = resp.read().decode("utf-8", errors="replace")
            return int(status), raw_text
    except urllib.error.HTTPError as exc:
        raw_text = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return int(exc.code), raw_text


def _build_agenthand_opening(title: str, message: str) -> str:
    """将通知标题与正文精简为一句直奔主题的电话开场白（只说客户是谁、要干什么）。"""
    clean_title = " ".join(str(title or "").split())
    visitor = ""
    if "新访客留资：" in clean_title:
        visitor = clean_title.split("新访客留资：", 1)[1].strip()
    intent = ""
    for line in str(message or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith(("咨询意向：", "事项：")):
            intent = s.split("：", 1)[1].strip()
            break
    if not intent:
        # 回退过滤掉紧急度与联系方式整行，保留核心诉求
        kept = [
            ln.strip()
            for ln in str(message or "").splitlines()
            if ln.strip() and not ln.strip().startswith(("紧急度：", "联系方式：", "联系："))
        ]
        intent = "，".join(kept) or clean_title
    if visitor and visitor not in ("未留名", "未留名访客"):
        text = f"松果前台，{visitor}：{intent}。"
    else:
        text = f"松果前台，{intent}。"
    return text[:180]


def build_payload(
    channel: str,
    title: str,
    message: str,
    urgency: str = "normal",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按目标通知通道构造标准 JSON payload。"""
    norm_channel = (channel or "").strip().lower()
    if norm_channel not in SUPPORTED_CHANNELS:
        raise ValueError(f"不支持的通知通道: {channel}")

    urgency_label = {
        "urgent": "[紧急]",
        "high": "[高]",
        "normal": "[常规]",
        "low": "[提示]",
    }.get((urgency or "normal").strip().lower(), f"[{urgency}]")

    full_text = f"{urgency_label} {title}\n{message}".strip()
    meta = dict(metadata) if isinstance(metadata, dict) else {}

    if norm_channel == "feishu":
        return {
            "msg_type": "text",
            "content": {"text": full_text},
        }
    if norm_channel in ("wecom", "dingtalk"):
        return {
            "msgtype": "text",
            "text": {"content": full_text},
        }
    if norm_channel == "pushplus":
        return {
            "title": f"{urgency_label} {title}".strip(),
            "content": str(message or "").strip() or full_text,
            "template": "txt",
        }
    if norm_channel == "serverchan":
        return {
            "title": f"{urgency_label} {title}".strip(),
            "desp": str(message or "").strip() or full_text,
        }
    # 通用 webhook 通道保留结构化字段
    return {
        "title": title,
        "message": message,
        "urgency": (urgency or "normal").strip().lower(),
        "timestamp": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "metadata": meta,
    }


def _check_channel_response(channel: str, status_code: int, resp_text: str) -> tuple[bool, str]:
    """校验 HTTP 状态码与各平台 JSON 业务返回码。"""
    if not (200 <= status_code < 300):
        return False, f"HTTP 状态异常: {status_code}"

    if not resp_text.strip():
        return True, f"发送成功 (HTTP {status_code})"

    try:
        parsed = json.loads(resp_text)
    except json.JSONDecodeError:
        return True, f"发送成功 (HTTP {status_code})"

    if not isinstance(parsed, dict):
        return True, f"发送成功 (HTTP {status_code})"

    if channel == "feishu":
        code = parsed.get("code", parsed.get("StatusCode"))
        if code is not None and code != 0:
            msg = parsed.get("msg", parsed.get("StatusMessage", "feishu_error"))
            return False, f"飞书接口返回错误 code={code}: {msg}"
    elif channel in ("wecom", "dingtalk"):
        errcode = parsed.get("errcode")
        if errcode is not None and errcode != 0:
            errmsg = parsed.get("errmsg", "platform_error")
            return False, f"平台返回错误 errcode={errcode}: {errmsg}"
    elif channel == "pushplus":
        code = parsed.get("code")
        if code is not None and int(code) != 200:
            msg = parsed.get("msg", "pushplus_error")
            return False, f"PushPlus 返回错误 code={code}: {msg}"
    elif channel == "serverchan":
        code = parsed.get("code")
        if code is not None and int(code) != 0:
            msg = parsed.get("message", parsed.get("errmsg", "serverchan_error"))
            return False, f"Server酱返回错误 code={code}: {msg}"

    return True, f"发送成功 (HTTP {status_code})"


def _resolve_channel_endpoint(channel: str, raw_target: str) -> tuple[str, dict[str, Any]]:
    """将通道配置（URL 或纯 Token/SendKey）解析为实际请求 URL 与附加 payload 字段。"""
    clean = (raw_target or "").strip()
    if channel == "pushplus":
        if "://" not in clean:
            return PUSHPLUS_ENDPOINT, {"token": clean}
        parsed = urllib.parse.urlsplit(clean)
        q = urllib.parse.parse_qs(parsed.query)
        token = (q.get("token") or [""])[0].strip()
        if token:
            base = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
            return base, {"token": token}
        return clean, {}
    if channel == "serverchan":
        if "://" not in clean:
            return SERVERCHAN_URL_TEMPLATE.format(key=urllib.parse.quote(clean, safe="")), {}
        return clean, {}
    return clean, {}


class Notifier:
    """支持防刷屏限流与 URL 脱敏的多通道通知器。"""

    def __init__(
        self,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        clock: Callable[[], float] | None = None,
        http_sender: HttpSender | None = None,
        agenthand_auth_path: str | Path | None = None,
        agenthand_sender: AuthHttpSender | None = None,
    ) -> None:
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self._clock = clock or time.monotonic
        self._http_sender = http_sender or _default_http_sender
        self._agenthand_auth_path = (
            Path(agenthand_auth_path) if agenthand_auth_path is not None else DEFAULT_AGENTHAND_AUTH_PATH
        )
        self._auth_lock = threading.Lock()
        self._agenthand_sender = agenthand_sender or _default_auth_http_sender
        self._lock = threading.Lock()
        self._last_sent: dict[tuple[str, str], float] = {}

    def reset_cooldown(self) -> None:
        """清空防刷屏冷却记录。"""
        with self._lock:
            self._last_sent.clear()

    def _check_and_mark_cooldown(
        self,
        channel: str,
        dedupe_key: str,
        bypass_cooldown: bool,
    ) -> tuple[bool, float]:
        """检查是否处于冷却期；未命中时立即占位，返回 (允许发送, 剩余秒数)。"""
        if bypass_cooldown or self.cooldown_seconds <= 0:
            return True, 0.0

        now = float(self._clock())
        bucket = (channel, dedupe_key)
        with self._lock:
            last = self._last_sent.get(bucket)
            if last is not None:
                elapsed = now - last
                if elapsed < self.cooldown_seconds:
                    return False, round(self.cooldown_seconds - elapsed, 1)
            self._last_sent[bucket] = now
            return True, 0.0

    def _rollback_cooldown(self, channel: str, dedupe_key: str, bypass_cooldown: bool) -> None:
        """发送失败时回滚限流占位，允许后续重试。"""
        if bypass_cooldown or self.cooldown_seconds <= 0:
            return
        with self._lock:
            self._last_sent.pop((channel, dedupe_key), None)

    def send(
        self,
        channel: str,
        webhook_url: str,
        title: str,
        message: str,
        urgency: str = "normal",
        key: str | None = None,
        metadata: dict[str, Any] | None = None,
        bypass_cooldown: bool = False,
        ticket: owner_reply.Ticket | None = None,
    ) -> tuple[bool, str, str]:
        """发送一条通知，返回结构化三元组 (ok, channel, detail)。"""
        norm_channel = (channel or "").strip().lower()
        if norm_channel not in SUPPORTED_CHANNELS:
            return False, norm_channel or "unknown", f"不支持的通知通道: {channel}"

        clean_url = (webhook_url or "").strip()
        if not clean_url:
            empty_hint = "未配置 AgentHand 接收号码" if norm_channel == "agenthand" else "未配置 Webhook 地址或推送 Token"
            return False, norm_channel, empty_hint

        dedupe_key = (key or f"{(urgency or 'normal').strip().lower()}:{title.strip()}").lower()

        if norm_channel == "agenthand":
            allowed, remaining = self._check_and_mark_cooldown(
                norm_channel,
                dedupe_key,
                bypass_cooldown,
            )
            if not allowed:
                return (
                    False,
                    norm_channel,
                    f"触发防刷屏限流，请在 {remaining} 秒后重试",
                )
            ok, detail = self._send_agenthand_call(
                target_number=clean_url,
                ticket=ticket,
                title=title,
                message=message,
            )
            # 网络失败时手机可能已经拨出，接待过程中保留冷却，避免再次呼叫。
            if not ok and ticket is None:
                self._rollback_cooldown(norm_channel, dedupe_key, bypass_cooldown)
            return ok, norm_channel, detail

        request_url, extra_fields = _resolve_channel_endpoint(norm_channel, clean_url)
        parsed = urllib.parse.urlsplit(request_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False, norm_channel, f"Webhook 地址格式非法: {mask_webhook_url(clean_url)}"

        allowed, remaining = self._check_and_mark_cooldown(
            norm_channel,
            dedupe_key,
            bypass_cooldown,
        )
        if not allowed:
            return (
                False,
                norm_channel,
                f"触发防刷屏限流，请在 {remaining} 秒后重试",
            )

        try:
            payload = build_payload(
                channel=norm_channel,
                title=title,
                message=message,
                urgency=urgency,
                metadata=metadata,
            )
            if extra_fields:
                payload.update(extra_fields)
            status_code, resp_text = self._http_sender(
                request_url,
                payload,
                self.timeout_seconds,
            )
            ok, detail = _check_channel_response(norm_channel, status_code, resp_text)
            if not ok:
                self._rollback_cooldown(norm_channel, dedupe_key, bypass_cooldown)
                return False, norm_channel, f"{detail} ({mask_webhook_url(clean_url)})"
            return True, norm_channel, detail
        except urllib.error.HTTPError as exc:
            self._rollback_cooldown(norm_channel, dedupe_key, bypass_cooldown)
            return (
                False,
                norm_channel,
                f"HTTP 错误 {exc.code} ({mask_webhook_url(clean_url)})",
            )
        except Exception as exc:
            self._rollback_cooldown(norm_channel, dedupe_key, bypass_cooldown)
            safe_err = _sanitize_error_text(str(exc), clean_url)
            return (
                False,
                norm_channel,
                f"通知发送失败: {safe_err} ({mask_webhook_url(clean_url)})",
            )

    def _refresh_agenthand_token(self, auth: dict[str, Any], timeout: float) -> bool:
        """使用 refresh_token 刷新 AgentHand OAuth 访问令牌并以 0600 权限落盘。"""
        token_url = str(auth.get("token_url") or "").strip()
        refresh_token = str(auth.get("refresh_token") or "").strip()
        client_id = str(auth.get("client_id") or "").strip()
        if not token_url or not refresh_token or not client_id:
            return False
        form_body = urllib.parse.urlencode(
            {
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh_token,
            }
        ).encode("utf-8")
        status, raw = self._agenthand_sender(
            token_url,
            form_body,
            {"Content-Type": "application/x-www-form-urlencoded"},
            timeout,
        )
        if not (200 <= status < 300):
            return False
        try:
            tok = json.loads(raw)
        except json.JSONDecodeError:
            return False
        new_access = str(tok.get("access_token") or "").strip()
        if not new_access:
            return False
        auth["access_token"] = new_access
        if tok.get("refresh_token"):
            auth["refresh_token"] = str(tok["refresh_token"])
        if tok.get("expires_in"):
            auth["expires_in"] = int(tok["expires_in"])
        auth["obtained_at"] = int(time.time())
        try:
            self._agenthand_auth_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self._agenthand_auth_path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(auth, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self._agenthand_auth_path)
        except OSError:
            pass
        return True

    def _agenthand_rpc(self, tool: str, args: dict[str, Any], deadline: float | None = None) -> dict[str, Any]:
        """共享 OAuth 刷新与 JSON/SSE 解码。读操作可重试，外呼仅在确定 401 后刷新一次。"""
        def timeout() -> float:
            if deadline is None:
                return max(22.0 if tool == "call_dial" else 12.0, self.timeout_seconds)
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise TimeoutError()
            return min(22.0 if tool == "call_dial" else 5.0, remaining)

        def read_auth() -> dict[str, Any]:
            auth = json.loads(self._agenthand_auth_path.read_text(encoding="utf-8"))
            if not isinstance(auth, dict) or not auth.get("mcp_url") or not auth.get("access_token"):
                raise ValueError("invalid auth")
            return auth

        with self._auth_lock:
            auth = read_auth()
            issued = int(auth.get("obtained_at") or 0)
            expires = int(auth.get("expires_in") or 0)
            if issued and expires and time.time() >= issued + expires - 300:
                self._refresh_agenthand_token(auth, timeout())

        body = json.dumps({
            "jsonrpc": "2.0", "id": time.time_ns() % 1000000000, "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        }, ensure_ascii=False).encode("utf-8")

        def invoke() -> tuple[int, str]:
            return self._agenthand_sender(auth["mcp_url"], body, {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": "Bearer " + auth["access_token"],
            }, timeout())

        status, raw = invoke()
        if status == 401:
            with self._auth_lock:
                latest = read_auth()
                if latest["access_token"] == auth["access_token"]:
                    if not self._refresh_agenthand_token(latest, timeout()):
                        raise ValueError("refresh refused")
                auth = latest
            status, raw = invoke()
        if not 200 <= status < 300:
            raise OSError("MCP HTTP failure")
        lines = [line[5:].strip() for line in raw.splitlines() if line.startswith("data:")]
        for chunk in reversed(lines or [raw]):
            if not chunk or chunk == "[DONE]":
                continue
            envelope = json.loads(chunk)
            if not isinstance(envelope, dict) or envelope.get("error"):
                raise ValueError("RPC error")
            if "result" not in envelope:
                continue
            result = envelope["result"]
            if not isinstance(result, dict) or result.get("isError"):
                raise ValueError("tool error")
            value = result.get("structuredContent")
            if value is None:
                blocks = result.get("content")
                if not isinstance(blocks, list) or not blocks or not isinstance(blocks[0], dict):
                    raise ValueError("missing result")
                payload = str(blocks[0].get("text") or "").strip()
                # 旧版仅返回 dialing，不能用它匹配来电。
                value = {"ok": True} if tool == "call_dial" and payload == "dialing" else json.loads(payload)
            if not isinstance(value, dict) or value.get("error_code") or value.get("ok") is False:
                raise ValueError("tool refused")
            return value
        raise ValueError("empty response")

    def read_call(self, tool: str, args: dict[str, Any], deadline: float) -> dict[str, Any]:
        if tool not in ("call_status", "call_summaries"):
            raise ValueError("read calls only")
        try:
            return self._agenthand_rpc(tool, args, deadline)
        except Exception:
            # 不向 HTTP 响应和日志传播令牌、通讯录、其他通话记录或网络错误正文。
            raise OSError("call read failed") from None

    def _send_agenthand_call(
        self,
        target_number: str,
        title: str,
        message: str,
        ticket: owner_reply.Ticket | None = None,
    ) -> tuple[bool, str]:
        masked = mask_webhook_url(target_number)
        if not self._agenthand_auth_path.is_file():
            return False, f"未找到 AgentHand 授权文件，请先完成配对 ({masked})"
        opening = _build_agenthand_opening(title, message)
        goal = "只用一句话说清客户需求，听完老板回复后直接礼貌挂断，不要复述确认。"
        if ticket is not None:
            opening = opening[:180] + owner_reply.OPENING
            goal = owner_reply.GOAL
        try:
            result = self._agenthand_rpc("call_dial", {
                "number": target_number, "opening": opening, "goal": goal,
            }, ticket.deadline if ticket else None)
        except Exception:
            return False, f"AgentHand 未确认外呼状态，请检查手机，勿重复拨号 ({masked})"
        if result.get("ok") is not True or result.get("outcome", "sent") != "sent" or result.get("scheduled"):
            return False, f"AgentHand 未确认立即外呼 ({masked})"
        if ticket is not None:
            ticket.target = target_number
            call_id = result.get("call_id")
            ticket.call_id = call_id.strip() if isinstance(call_id, str) else ""
            ticket.contact = str(result.get("matched_contact") or "")
            ticket.tail = str(result.get("matched_tail") or "")
        return True, f"已通过 AgentHand 发起外呼 ({masked})"

    def send_from_settings(
        self,
        settings: dict[str, Any],
        title: str,
        message: str,
        urgency: str = "normal",
        key: str | None = None,
        metadata: dict[str, Any] | None = None,
        bypass_cooldown: bool = False,
    ) -> tuple[bool, str, str]:
        """从店铺设置字典中读取通道与 Webhook 地址并发送通知。"""
        channel = str(settings.get("notify_channel") or "feishu").strip().lower()
        webhook_url = str(settings.get("notify_webhook_url") or "").strip()
        if not webhook_url:
            # 兼容按通道分别保存的键名
            webhook_url = str(settings.get(f"{channel}_webhook_url") or "").strip()
        return self.send(
            channel=channel,
            webhook_url=webhook_url,
            title=title,
            message=message,
            urgency=urgency,
            key=key,
            metadata=metadata,
            bypass_cooldown=bypass_cooldown,
        )


_default_notifier = Notifier()


def send_notification(
    channel: str,
    webhook_url: str,
    title: str,
    message: str,
    urgency: str = "normal",
    key: str | None = None,
    metadata: dict[str, Any] | None = None,
    bypass_cooldown: bool = False,
) -> tuple[bool, str, str]:
    """模块级快捷通知发送函数（共享默认 60s 限流器）。"""
    return _default_notifier.send(
        channel=channel,
        webhook_url=webhook_url,
        title=title,
        message=message,
        urgency=urgency,
        key=key,
        metadata=metadata,
        bypass_cooldown=bypass_cooldown,
    )
