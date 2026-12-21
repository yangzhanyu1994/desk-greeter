"""2.4 英寸触屏迎宾待机 UI（640x480，适配 MaixPy）。

重要约束：
1. 板载字体 SourceHanSansCN-Regular.otf 不支持 Emoji，所有文本严禁出现 Emoji。
2. 无 maix 包时可安全 import，便于电脑端运行单元测试。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional, Tuple


SCREEN_WIDTH = 640
SCREEN_HEIGHT = 480
DEFAULT_FONT_PATH = "/maixapp/assets/SourceHanSansCN-Regular.otf"
DEFAULT_QR_PATH = "data/owner_qr.png"

# 触控热区定义：(x1, y1, x2, y2)
HITBOX_CONSULT: Tuple[int, int, int, int] = (32, 316, 336, 404)
HITBOX_EXIT: Tuple[int, int, int, int] = (530, 434, 626, 474)


def _in_box(x: int, y: int, box: Tuple[int, int, int, int]) -> bool:
    x1, y1, x2, y2 = box
    return x1 <= x <= x2 and y1 <= y <= y2


def hit_test(x: int, y: int) -> Optional[str]:
    """根据触屏坐标判断命中按钮，返回 consult / exit / None。"""
    if _in_box(x, y, HITBOX_CONSULT):
        return "consult"
    if _in_box(x, y, HITBOX_EXIT):
        return "exit"
    return None


def wrap_text(text: str, max_chars: int = 16, max_lines: int = 3) -> List[str]:
    """按字符宽度对中英文混合提示语进行轻量换行。"""
    raw = str(text or "").strip()
    if not raw:
        return []
    lines: List[str] = []
    for paragraph in raw.splitlines():
        p = paragraph.strip()
        if not p:
            continue
        while len(p) > max_chars:
            lines.append(p[:max_chars])
            p = p[max_chars:]
            if len(lines) >= max_lines:
                return lines
        if p:
            lines.append(p)
            if len(lines) >= max_lines:
                return lines
    return lines[:max_lines]


@dataclass
class BoardViewState:
    """迎宾屏幕渲染所需的数据模型。"""

    shop_name: str = "欢迎光临"
    status_badge: str = "AI 接待员在线"
    welcome_text: str = "走近或点击下方按钮，开始语音咨询商品与活动。"
    business_hours: str = "09:00 - 21:00"
    wifi_name: str = ""
    wifi_password: str = ""
    ip_address: str = "--"
    today_visitors: int = 0
    mode: str = "STANDBY"
    notice_text: str = ""
    qr_path: str = DEFAULT_QR_PATH


def status_message_for_mode(mode: str, default_badge: str = "AI 接待员在线") -> Tuple[str, str]:
    """根据状态机模式返回主状态标签与副提示语（纯文本，无 Emoji）。"""
    upper = str(mode or "STANDBY").upper()
    if upper in ("HANDOFF_ACTIVE", "ACTIVE"):
        return ("正在唤醒", "正在唤醒 AI 接待员...")
    if upper == "HANDOFF_STANDBY":
        return ("会话结束", "正在返回待机画面...")
    if upper == "ERROR_RECOVER":
        return ("服务异常", "网络/凭证异常，请扫码联系老板")
    if upper == "BOOT":
        return ("启动中", "系统初始化中，请稍候...")
    return (default_badge or "AI 接待员在线", "")


def has_maix() -> bool:
    """检查当前环境是否可用 maix 模块。"""
    try:
        import maix  # type: ignore # noqa: F401
        return True
    except ImportError:
        return False


class BoardUI:
    """基于 MaixPy image/display 的 640x480 迎宾待机屏渲染器。"""

    def __init__(
        self,
        *,
        font_path: str = DEFAULT_FONT_PATH,
        width: int = SCREEN_WIDTH,
        height: int = SCREEN_HEIGHT,
    ) -> None:
        self.width = width
        self.height = height
        self.font_path = font_path
        self._maix_image: Any = None
        self._font_loaded = False
        self._qr_cache_path: Optional[str] = None
        self._qr_cache_mtime: Optional[float] = None
        self._qr_cache_img: Any = None
        self._init_maix_image()

    def _init_maix_image(self) -> None:
        try:
            from maix import image  # type: ignore
        except ImportError:
            self._maix_image = None
            return

        self._maix_image = image
        if Path(self.font_path).is_file():
            try:
                image.load_font("desk_cn", self.font_path, size=24)
                image.set_default_font("desk_cn")
                self._font_loaded = True
            except Exception:
                self._font_loaded = False

    def _load_qr_image(self, qr_path: str) -> Any:
        if self._maix_image is None or not qr_path:
            return None
        path = Path(qr_path)
        if not path.is_file():
            self._qr_cache_path = None
            self._qr_cache_img = None
            return None
        try:
            mtime = path.stat().st_mtime
            if self._qr_cache_path == str(path) and self._qr_cache_mtime == mtime:
                return self._qr_cache_img
            qr_img = self._maix_image.load(str(path))
            qr_img = qr_img.resize(220, 220)
            self._qr_cache_path = str(path)
            self._qr_cache_mtime = mtime
            self._qr_cache_img = qr_img
            return qr_img
        except Exception:
            return None

    def _color(self, r: int, g: int, b: int) -> Any:
        return self._maix_image.Color.from_rgb(r, g, b)

    def render(self, view: BoardViewState) -> Any:
        """渲染一帧 640x480 图像；无 maix 环境时返回 None。"""
        if self._maix_image is None:
            return None

        img_mod = self._maix_image
        canvas = img_mod.Image(self.width, self.height)

        bg = self._color(18, 24, 38)
        card_bg = self._color(30, 41, 59)
        accent = self._color(37, 99, 235)
        accent_warn = self._color(217, 119, 6)
        accent_err = self._color(220, 38, 38)
        accent_ok = self._color(22, 163, 74)
        text_main = self._color(248, 250, 252)
        text_muted = self._color(148, 163, 184)
        bar_bg = self._color(15, 23, 42)
        btn_exit_bg = self._color(51, 65, 85)

        canvas.draw_rect(0, 0, self.width, self.height, color=bg, thickness=-1)

        badge_text, mode_notice = status_message_for_mode(view.mode, view.status_badge)
        upper_mode = str(view.mode or "STANDBY").upper()
        if upper_mode == "ERROR_RECOVER":
            badge_color = accent_err
        elif upper_mode in ("HANDOFF_ACTIVE", "ACTIVE"):
            badge_color = accent_warn
        else:
            badge_color = accent_ok

        # 左侧主卡片：店名、状态标签、引导语、触控按钮
        canvas.draw_rect(20, 20, 336, 396, color=card_bg, thickness=-1)

        # 状态标签
        canvas.draw_rect(36, 38, 188, 36, color=badge_color, thickness=-1)
        canvas.draw_string(48, 44, badge_text[:10], color=text_main, scale=1.0)

        # 店名标题
        canvas.draw_string(36, 94, (view.shop_name or "欢迎光临")[:12], color=text_main, scale=1.6)

        # 引导语或状态提示语
        display_text = view.notice_text or mode_notice or view.welcome_text
        lines = wrap_text(display_text, max_chars=14, max_lines=4)
        y_cursor = 166
        for line in lines:
            canvas.draw_string(36, y_cursor, line, color=text_muted, scale=1.0)
            y_cursor += 34

        # 「点击咨询」主触控按钮
        bx1, by1, bx2, by2 = HITBOX_CONSULT
        btn_color = accent if upper_mode == "STANDBY" else btn_exit_bg
        canvas.draw_rect(bx1, by1, bx2 - bx1, by2 - by1, color=btn_color, thickness=-1)
        btn_label = "点击咨询" if upper_mode == "STANDBY" else "请稍候"
        canvas.draw_string(bx1 + 94, by1 + 28, btn_label, color=text_main, scale=1.3)

        # 右侧卡片：二维码或营业时间/Wi-Fi 信息（卡片区域 x=372..620, y=20..416）
        canvas.draw_rect(372, 20, 248, 396, color=card_bg, thickness=-1)
        qr_img = self._load_qr_image(view.qr_path)
        if qr_img is not None:
            canvas.draw_string(424, 38, "扫码联系老板", color=text_main, scale=1.1)
            # 220x220 二维码在右侧 248px 宽卡片内水平居中 (372 + (248 - 220) // 2 = 386)
            canvas.draw_image(386, 82, qr_img)
            canvas.draw_string(390, 320, f"营业: {view.business_hours[:14]}", color=text_muted, scale=0.9)
            if view.wifi_name:
                canvas.draw_string(390, 356, f"WiFi: {view.wifi_name[:12]}", color=text_muted, scale=0.9)
        else:
            canvas.draw_string(404, 48, "门店信息", color=text_main, scale=1.3)
            canvas.draw_string(396, 118, "营业时间", color=text_muted, scale=0.95)
            canvas.draw_string(396, 152, (view.business_hours or "09:00 - 21:00")[:14], color=text_main, scale=1.0)
            canvas.draw_string(396, 218, "门店 Wi-Fi", color=text_muted, scale=0.95)
            wifi_line = view.wifi_name[:14] if view.wifi_name else "未设置"
            canvas.draw_string(396, 252, wifi_line, color=text_main, scale=1.0)
            if view.wifi_password:
                canvas.draw_string(396, 290, f"密码: {view.wifi_password[:12]}", color=text_muted, scale=0.9)
            canvas.draw_string(396, 348, "可在后台上传二维码", color=text_muted, scale=0.85)

        # 底部状态栏
        canvas.draw_rect(0, 428, self.width, 52, color=bar_bg, thickness=-1)
        canvas.draw_string(20, 442, f"IP: {view.ip_address}", color=text_muted, scale=0.9)
        canvas.draw_string(280, 442, f"今日接待: {view.today_visitors}", color=text_muted, scale=0.9)

        ex1, ey1, ex2, ey2 = HITBOX_EXIT
        canvas.draw_rect(ex1, ey1, ex2 - ex1, ey2 - ey1, color=btn_exit_bg, thickness=-1)
        canvas.draw_string(ex1 + 22, ey1 + 8, "退出", color=text_main, scale=0.95)

        return canvas

    def show(self, disp: Any, view: BoardViewState) -> bool:
        """渲染并推送到 Maix display；无硬件时安全返回 False。"""
        if disp is None:
            return False
        frame = self.render(view)
        if frame is None:
            return False
        disp.show(frame)
        return True
