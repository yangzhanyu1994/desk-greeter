"""DeskGreeter 多通道老板通知模块。

支持飞书 (feishu)、企业微信 (wecom)、钉钉 (dingtalk) 与通用 HTTP Webhook (webhook)。
内置 60 秒同类事件防刷屏限流，并对所有日志/报错中的 Webhook URL 做脱敏处理。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Callable

SUPPORTED_CHANNELS = ("feishu", "wecom", "dingtalk", "webhook")
DEFAULT_COOLDOWN_SECONDS = 60.0
DEFAULT_TIMEOUT_SECONDS = 8.0

HttpSender = Callable[[str, dict[str, Any], float], tuple[int, str]]


def mask_webhook_url(url: str) -> str:
    """脱敏 Webhook URL，绝不在返回值或报错中泄露完整密钥/令牌。"""
    raw = (url or "").strip()
    if not raw:
        return "<empty>"
    try:
        parsed = urllib.parse.urlsplit(raw)
        if not parsed.scheme or not parsed.netloc:
            return "<invalid-url>"
        path = parsed.path or ""
        tail = path[-4:] if len(path) >= 8 else ""
        return f"{parsed.scheme}://{parsed.netloc}/***{tail}"
    except Exception:
        return "<masked-url>"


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

    return True, f"发送成功 (HTTP {status_code})"


class Notifier:
    """支持防刷屏限流与 URL 脱敏的多通道通知器。"""

    def __init__(
        self,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        clock: Callable[[], float] | None = None,
        http_sender: HttpSender | None = None,
    ) -> None:
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self._clock = clock or time.monotonic
        self._http_sender = http_sender or _default_http_sender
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
    ) -> tuple[bool, str, str]:
        """发送一条通知，返回结构化三元组 (ok, channel, detail)。"""
        norm_channel = (channel or "").strip().lower()
        if norm_channel not in SUPPORTED_CHANNELS:
            return False, norm_channel or "unknown", f"不支持的通知通道: {channel}"

        clean_url = (webhook_url or "").strip()
        if not clean_url:
            return False, norm_channel, "未配置 Webhook 地址"

        parsed = urllib.parse.urlsplit(clean_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False, norm_channel, f"Webhook 地址格式非法: {mask_webhook_url(clean_url)}"

        dedupe_key = (key or f"{(urgency or 'normal').strip().lower()}:{title.strip()}").lower()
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
            status_code, resp_text = self._http_sender(
                clean_url,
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
