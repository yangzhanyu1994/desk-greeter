"""2.4 英寸触屏迎宾待机 UI（640x480，适配 MaixPy）。

视觉规范：曜石黑 (#0F1012) + 暖香槟金 (#D4AF6E) + 象牙白 (#F5F3EE) + AI 声波光环。

重要约束：
1. 板载字体 SourceHanSansCN-Regular.otf 不支持 Emoji，所有文本严禁出现 Emoji。
2. 无 maix 包时可安全 import，便于电脑端运行单元测试。
3. 仅使用 MaixPy 原生矩形、圆形、线条与文字绘制 API，零重型依赖。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional, Tuple


SCREEN_WIDTH = 640
SCREEN_HEIGHT = 480
DEFAULT_FONT_PATH = "/maixapp/share/font/SourceHanSansCN-Regular.otf"
FALLBACK_FONT_PATHS = (
    "/maixapp/share/font/SourceHanSansCN-Regular.otf",
    "/maixapp/assets/SourceHanSansCN-Regular.otf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
)
DEFAULT_QR_PATH = "data/owner_qr.png"

# 触控热区定义：(x1, y1, x2, y2)
HITBOX_CONSULT: Tuple[int, int, int, int] = (28, 344, 370, 408)
HITBOX_SHOP_MODE: Tuple[int, int, int, int] = (408, 352, 596, 400)
HITBOX_EXIT: Tuple[int, int, int, int] = (534, 442, 612, 472)


def _in_box(x: int, y: int, box: Tuple[int, int, int, int]) -> bool:
    x1, y1, x2, y2 = box
    return x1 <= x <= x2 and y1 <= y <= y2


def hit_test(x: int, y: int) -> Optional[str]:
    """根据触屏坐标判断命中按钮，返回 consult / shop_mode / exit / None。"""
    if _in_box(x, y, HITBOX_CONSULT):
        return "consult"
    if _in_box(x, y, HITBOX_SHOP_MODE):
        return "shop_mode"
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

    shop_name: str = "Aqara智能家居门店"
    status_badge: str = "值守中"
    welcome_text: str = "走近我，或拿起商品直接问价\n支持随时打断 · 轻触下方交谈"
    business_hours: str = "09:00 - 21:00"
    wifi_name: str = ""
    wifi_password: str = ""
    ip_address: str = "--"
    today_visitors: int = 0
    mode: str = "STANDBY"
    notice_text: str = ""
    waiting_owner: bool = False
    shop_mode_confirm: str = ""  # "" | "open_shop" | "close_shop"
    qr_path: str = DEFAULT_QR_PATH
    matched_item_name: str = ""
    matched_item_price: str = ""
    matched_item_image_path: str = ""
    matched_item_status: str = ""
    matched_item_highlights: str = ""
    anim_phase: int = 0
    presence_progress: float = 0.0


def status_message_for_mode(mode: str, default_badge: str = "AI 接待员在线") -> Tuple[str, str]:
    """根据状态机模式返回主状态标签与副提示语（纯文本，无 Emoji）。"""
    upper = str(mode or "STANDBY").upper()
    if upper in ("HANDOFF_ACTIVE", "ACTIVE"):
        return ("接待中", "我在听，请讲...")
    if upper == "HANDOFF_STANDBY":
        return ("暂离", "正在返回待机画面...")
    if upper == "ERROR_RECOVER":
        return ("服务异常", "网络/凭证异常，请扫码联系老板")
    if upper == "BOOT":
        return ("启动中", "系统初始化中，请稍候...")
    return (default_badge or "值守中", "")


def has_maix() -> bool:
    """检查当前环境是否可用 maix 模块。"""
    try:
        import maix  # type: ignore # noqa: F401
        return True
    except ImportError:
        return False


class BoardUI:
    """基于 MaixPy image/display 的 640x480 曜石黑暖金迎宾待机屏渲染器。"""

    def __init__(
        self,
        *,
        font_path: str = DEFAULT_FONT_PATH,
        width: int = SCREEN_WIDTH,
        height: int = SCREEN_HEIGHT,
        data_dir: Optional[str | Path] = None,
    ) -> None:
        self.width = width
        self.height = height
        self.font_path = font_path
        self.data_dir = Path(data_dir) if data_dir is not None else Path("data")
        self._maix_image: Any = None
        self._font_loaded = False
        self._qr_cache_path: Optional[str] = None
        self._qr_cache_mtime: Optional[float] = None
        self._qr_cache_img: Any = None
        self._item_cache_path: Optional[str] = None
        self._item_cache_mtime: Optional[float] = None
        self._item_cache_img: Any = None
        self._init_maix_image()

    def _init_maix_image(self) -> None:
        try:
            from maix import image  # type: ignore
        except ImportError:
            self._maix_image = None
            return

        self._maix_image = image
        candidates: List[str] = []
        if self.font_path:
            candidates.append(self.font_path)
        for fp in FALLBACK_FONT_PATHS:
            if fp not in candidates:
                candidates.append(fp)

        for candidate in candidates:
            if Path(candidate).is_file():
                try:
                    image.load_font("desk_cn", candidate, size=24)
                    image.set_default_font("desk_cn")
                    self._font_loaded = True
                    return
                except Exception:
                    continue
        self._font_loaded = False
        print(f"[BoardUI] 警告: 未找到可用中文字体，已探测路径: {candidates}", flush=True)

    def _load_qr_image(self, qr_path: str, size: int = 176) -> Any:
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
            qr_img = qr_img.resize(size, size)
            self._qr_cache_path = str(path)
            self._qr_cache_mtime = mtime
            self._qr_cache_img = qr_img
            return qr_img
        except Exception:
            return None

    def _resolve_item_image_path(self, image_path: str) -> Optional[Path]:
        """解析商品图片路径（兼容绝对路径与便携相对路径，防路径穿越）。"""
        raw = str(image_path or "").strip()
        if not raw:
            return None
        candidate = Path(raw)
        if candidate.is_absolute():
            return candidate if candidate.is_file() else None

        # 拒绝包含 .. 越级的相对路径
        if ".." in candidate.parts:
            return None

        data_root = self.data_dir.resolve()
        search_paths = (
            candidate,
            self.data_dir / candidate,
            self.data_dir / "catalog_images" / candidate.name,
        )
        for p in search_paths:
            try:
                resolved = p.resolve()
                # 相对 data_dir 解析时校验未逃逸数据目录（第一项保留 CWD 兼容）
                if p is not candidate:
                    try:
                        resolved.relative_to(data_root)
                    except ValueError:
                        continue
                if resolved.is_file():
                    return resolved
            except OSError:
                continue
        return None

    def _load_item_image(self, image_path: str, size: int = 176) -> Any:
        """加载并缓存商品入库照片（缩放至 176x176），失败安全返回 None。"""
        if self._maix_image is None or not image_path:
            return None
        path = self._resolve_item_image_path(image_path)
        if path is None:
            self._item_cache_path = None
            self._item_cache_img = None
            return None
        try:
            mtime = path.stat().st_mtime
            if self._item_cache_path == str(path) and self._item_cache_mtime == mtime:
                return self._item_cache_img
            item_img = self._maix_image.load(str(path))
            item_img = item_img.resize(size, size)
            self._item_cache_path = str(path)
            self._item_cache_mtime = mtime
            self._item_cache_img = item_img
            return item_img
        except Exception:
            return None

    def _color(self, r: int, g: int, b: int) -> Any:
        return self._maix_image.Color.from_rgb(r, g, b)

    def _draw_circle_safe(
        self,
        canvas: Any,
        cx: int,
        cy: int,
        radius: int,
        color: Any,
        thickness: int = 1,
    ) -> None:
        """安全调用 draw_circle，若固件参数签名差异则静默回退到 draw_rect。"""
        draw_circle = getattr(canvas, "draw_circle", None)
        if callable(draw_circle):
            try:
                draw_circle(cx, cy, radius, color=color, thickness=thickness)
                return
            except Exception:
                pass
        canvas.draw_rect(
            cx - radius,
            cy - radius,
            radius * 2,
            radius * 2,
            color=color,
            thickness=thickness,
        )

    def _draw_line_safe(
        self,
        canvas: Any,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        color: Any,
        thickness: int = 1,
    ) -> None:
        """安全绘制分隔线。"""
        draw_line = getattr(canvas, "draw_line", None)
        if callable(draw_line):
            try:
                draw_line(x1, y1, x2, y2, color=color, thickness=thickness)
                return
            except Exception:
                pass
        canvas.draw_rect(x1, y1, max(1, x2 - x1), max(1, thickness), color=color, thickness=-1)

    def _draw_corner_accents(
        self,
        canvas: Any,
        x: int,
        y: int,
        w: int,
        h: int,
        color: Any,
        length: int = 8,
    ) -> None:
        """在卡片四角绘制极细 L 型暖金角标，提升精品展厅工业设计质感。"""
        # 左上
        canvas.draw_rect(x, y, length, 1, color=color, thickness=-1)
        canvas.draw_rect(x, y, 1, length, color=color, thickness=-1)
        # 右上
        canvas.draw_rect(x + w - length, y, length, 1, color=color, thickness=-1)
        canvas.draw_rect(x + w - 1, y, 1, length, color=color, thickness=-1)
        # 左下
        canvas.draw_rect(x, y + h - 1, length, 1, color=color, thickness=-1)
        canvas.draw_rect(x, y + h - length, 1, length, color=color, thickness=-1)
        # 右下
        canvas.draw_rect(x + w - length, y + h - 1, length, 1, color=color, thickness=-1)
        canvas.draw_rect(x + w - 1, y + h - length, 1, length, color=color, thickness=-1)

    def _draw_ai_halo(
        self,
        canvas: Any,
        cx: int,
        cy: int,
        outer_color: Any,
        inner_color: Any,
        bar_main: Any,
        bar_bright: Any,
        fill_bg: Any,
        phase: int = 0,
        tracking: bool = False,
    ) -> None:
        """绘制 AI 接待员声波光环（双同心圆环 + 5 根呼吸微律动声波柱）。"""
        ring_color = inner_color if tracking else outer_color
        self._draw_circle_safe(canvas, cx, cy, 42, color=ring_color, thickness=1)
        self._draw_circle_safe(canvas, cx, cy, 31, color=fill_bg, thickness=-1)
        self._draw_circle_safe(canvas, cx, cy, 31, color=inner_color, thickness=2)

        # 4 组柔和声波柱高度序列，随 phase % 4 呼吸律动
        wave_frames = (
            (10, 20, 30, 18, 12),
            (14, 26, 22, 24, 14),
            (12, 18, 28, 20, 10),
            (16, 22, 20, 26, 12),
        )
        heights = wave_frames[int(phase) % 4]
        bar_w = 3
        gap = 5
        total_w = len(heights) * bar_w + (len(heights) - 1) * gap
        start_x = cx - total_w // 2
        for idx, h in enumerate(heights):
            bx = start_x + idx * (bar_w + gap)
            by = cy - h // 2
            color = bar_bright if idx == 2 else bar_main
            canvas.draw_rect(bx, by, bar_w, h, color=color, thickness=-1)

    def render(self, view: BoardViewState) -> Any:
        """渲染一帧 640x480 图像；无 maix 环境时返回 None。"""
        if self._maix_image is None:
            return None

        canvas = self._maix_image.Image(self.width, self.height)

        # 曜石黑 + 暖香槟金 + 象牙白 配色表
        bg = self._color(15, 16, 18)              # #0F1012 曜石黑
        card_bg = self._color(23, 24, 28)         # #17181C 抬升卡片
        line_dim = self._color(34, 36, 42)        # 顶/底细分隔线
        border_card = self._color(40, 42, 49)     # 卡片细描边
        gold = self._color(212, 175, 110)         # #D4AF6E 暖香槟金
        gold_bright = self._color(230, 203, 151)  # 柔和亮金
        teal = self._color(78, 197, 162)          # 唤醒态青绿
        err_red = self._color(224, 108, 108)      # 异常态克制暗红
        ivory = self._color(245, 243, 238)        # #F5F3EE 象牙白
        muted = self._color(157, 161, 172)        # 次要文字
        subtle = self._color(115, 120, 130)       # 眉标/辅助文字
        dark_text = self._color(18, 19, 22)       # 金底深黑字
        btn_dim_bg = self._color(40, 42, 49)      # 非待机按钮底色
        qr_mat = self._color(250, 249, 246)       # 二维码白色垫底

        upper_mode = str(view.mode or "STANDBY").upper()
        if upper_mode == "ERROR_RECOVER":
            accent = err_red
            accent_soft = err_red
            pill_label = "异常"
            role_tag = "需要协助"
            hero_title = "请扫码联系店长"
            default_sub = "网络或凭证暂不可用\n请扫码联系店长协助处理"
        elif upper_mode in ("HANDOFF_ACTIVE", "ACTIVE"):
            accent = teal
            accent_soft = teal
            pill_label = "接待中"
            if view.notice_text:
                if view.waiting_owner:
                    accent = gold
                    accent_soft = gold_bright
                    pill_label = "通话中"
                    role_tag = "正在联系店长"
                    hero_title = "与店长通话中"
                else:
                    role_tag = "店长回复"
                    hero_title = "店长回复"
                default_sub = view.notice_text
            elif view.matched_item_name:
                accent = gold
                accent_soft = gold_bright
                role_tag = "已识别商品"
                hero_title = view.matched_item_name
                price_part = view.matched_item_price or "请咨询店长"
                status_part = f" · {view.matched_item_status}" if view.matched_item_status else ""
                hl_part = f"\n{view.matched_item_highlights}" if view.matched_item_highlights else "\n请核对右侧入库商品信息"
                default_sub = f"标价：{price_part}{status_part}{hl_part}"
            else:
                role_tag = "正在倾听"
                hero_title = "我在听，请讲..."
                default_sub = "请把商品对准镜头或直接问价\n若看不清会提示您拿近或放远"
        elif upper_mode == "HANDOFF_STANDBY":
            accent = muted
            accent_soft = muted
            pill_label = "暂离"
            role_tag = "会话结束"
            hero_title = "欢迎下次光临"
            default_sub = "正在返回待机画面\n感谢您的咨询"
        elif upper_mode == "BOOT":
            accent = gold
            accent_soft = gold_bright
            pill_label = "启动中"
            role_tag = "系统初始化"
            hero_title = "正在准备服务"
            default_sub = "请稍候片刻\n完成后即可语音咨询"
        else:
            accent = gold
            accent_soft = gold_bright
            pill_label = "值守中"
            role_tag = "智能导购在线"
            hero_title = "你好，想了解哪款？"
            default_sub = view.welcome_text or "走近我，或拿起商品直接问价\n支持随时打断 · 轻触下方交谈"

        # 1. 背景
        canvas.draw_rect(0, 0, self.width, self.height, color=bg, thickness=-1)

        # 2. 极简顶部眉标栏 (y=0..56)
        self._draw_circle_safe(canvas, 34, 28, 4, color=accent, thickness=-1)
        display_shop = (view.shop_name or "Aqara智能家居门店")[:14]
        canvas.draw_string(48, 16, display_shop, color=ivory, scale=0.95)
        est_w = sum(22 if ord(ch) > 127 else 12 for ch in display_shop) * 0.95
        if 48 + est_w + 18 <= 390:
            canvas.draw_string(int(48 + est_w + 16), 20, "AI CONCIERGE", color=subtle, scale=0.65)

        # 右侧细边框状态胶囊（文字按字符宽度近似居中）
        px, py, pw, ph = 526, 14, 86, 28
        canvas.draw_rect(px, py, pw, ph, color=accent, thickness=1)
        pill_text = pill_label[:6]
        pill_w = sum(17 if ord(ch) > 127 else 9 for ch in pill_text) * 0.72
        pill_tx = int(px + max(6, (pw - pill_w) / 2))
        canvas.draw_string(pill_tx, py + 5, pill_text, color=accent_soft, scale=0.72)
        self._draw_line_safe(canvas, 0, 56, self.width, 56, color=line_dim, thickness=1)

        # 近距感知状态（0.0 < presence_progress < 1.0）
        progress = max(0.0, min(1.0, float(view.presence_progress or 0.0)))
        is_tracking = upper_mode == "STANDBY" and 0.0 < progress < 1.0
        if is_tracking:
            role_tag = "检测到您走近..."

        # 3. 左侧主舞台 (x=28..370)
        # AI 声波光环
        self._draw_ai_halo(
            canvas,
            cx=72,
            cy=136,
            outer_color=border_card,
            inner_color=accent,
            bar_main=accent,
            bar_bright=accent_soft,
            fill_bg=card_bg,
            phase=view.anim_phase,
            tracking=is_tracking,
        )

        # 状态角色词与主问候标题
        canvas.draw_string(130, 102, role_tag[:12], color=accent, scale=0.72)
        canvas.draw_string(130, 130, hero_title[:12], color=ivory, scale=1.08)

        # 细强调短线 + 副文案
        canvas.draw_rect(28, 212, 36, 2, color=accent, thickness=-1)
        sub_source = view.notice_text or default_sub
        sub_lines = wrap_text(sub_source, max_chars=18, max_lines=3)
        y_cursor = 228
        for line in sub_lines:
            canvas.draw_string(28, y_cursor, line, color=muted, scale=0.82)
            y_cursor += 30

        # 主 CTA 按钮：HITBOX_CONSULT = (28, 344, 370, 408)
        bx1, by1, bx2, by2 = HITBOX_CONSULT
        if upper_mode == "STANDBY":
            canvas.draw_rect(bx1, by1, bx2 - bx1, by2 - by1, color=gold, thickness=-1)
            canvas.draw_string(bx1 + 26, by1 + 19, "开始语音咨询", color=dark_text, scale=0.98)
            canvas.draw_string(bx2 - 80, by1 + 22, "轻触 >", color=dark_text, scale=0.78)
            if is_tracking:
                # 底部内缘暖亮金近距感知进度条（高 4px）
                bar_full = bx2 - bx1
                bar_w = max(8, int(bar_full * progress))
                canvas.draw_rect(bx1, by2 - 4, bar_full, 4, color=dark_text, thickness=-1)
                canvas.draw_rect(bx1, by2 - 4, bar_w, 4, color=ivory, thickness=-1)
        else:
            canvas.draw_rect(bx1, by1, bx2 - bx1, by2 - by1, color=btn_dim_bg, thickness=-1)
            canvas.draw_rect(
                bx1, by1, bx2 - bx1, by2 - by1, color=gold if view.waiting_owner else border_card, thickness=1
            )
            if view.waiting_owner:
                busy_label = "正在与店长通话中..."
                busy_color = gold_bright
            else:
                busy_label = "请稍候..." if upper_mode != "ERROR_RECOVER" else "扫码联系店长"
                busy_color = muted
            canvas.draw_string(bx1 + 26, by1 + 19, busy_label, color=busy_color, scale=0.95)

        # 4. 右侧服务卡 (x=392..612, y=72..410, 1px 描边 + 四角 L 型暖金角标)
        cx1, cy1, cw, ch = 392, 72, 220, 338
        canvas.draw_rect(cx1, cy1, cw, ch, color=card_bg, thickness=-1)
        canvas.draw_rect(cx1, cy1, cw, ch, color=border_card, thickness=1)
        self._draw_corner_accents(canvas, cx1, cy1, cw, ch, color=gold, length=8)

        if view.matched_item_name:
            # 商品核对卡：命中问价时展示入库照片、换行商品名、暖金价格与库存状态
            canvas.draw_string(cx1 + 60, cy1 + 14, "商品核对", color=gold, scale=0.86)
            frame_x, frame_y, frame_s = cx1 + 14, cy1 + 48, 192
            item_img = self._load_item_image(view.matched_item_image_path, size=176)
            if item_img is not None:
                canvas.draw_rect(frame_x, frame_y, frame_s, frame_s, color=bg, thickness=-1)
                canvas.draw_rect(frame_x, frame_y, frame_s, frame_s, color=border_card, thickness=1)
                canvas.draw_image(frame_x + 8, frame_y + 8, item_img)
            else:
                canvas.draw_rect(frame_x, frame_y, frame_s, frame_s, color=bg, thickness=-1)
                canvas.draw_rect(frame_x, frame_y, frame_s, frame_s, color=border_card, thickness=1)
                canvas.draw_string(frame_x + 36, frame_y + 82, "暂无入库照片", color=subtle, scale=0.76)
            self._draw_line_safe(canvas, cx1 + 16, cy1 + 248, cx1 + cw - 16, cy1 + 248, color=line_dim, thickness=1)
            name_lines = wrap_text(view.matched_item_name, max_chars=11, max_lines=2)
            name_y = cy1 + 256
            for nline in name_lines:
                canvas.draw_string(cx1 + 18, name_y, nline, color=ivory, scale=0.74)
                name_y += 22
            price_y = cy1 + 302
            price_text = view.matched_item_price[:10] if view.matched_item_price else "请咨询店长"
            canvas.draw_string(cx1 + 18, price_y, price_text, color=gold_bright, scale=0.84)
            if view.matched_item_status:
                canvas.draw_string(cx1 + 136, price_y + 3, view.matched_item_status[:6], color=muted, scale=0.66)
        else:
            is_closed = "打烊" in str(view.status_badge or "")
            mode_label = "已打烊" if is_closed else "营业中"
            mode_btn_text = "开始营业 >" if is_closed else "闭店打烊 >"
            sx1, sy1, sx2, sy2 = HITBOX_SHOP_MODE

            qr_img = self._load_qr_image(view.qr_path, size=164)
            if qr_img is not None:
                canvas.draw_string(cx1 + 42, cy1 + 12, "扫码联系店长", color=ivory, scale=0.86)
                mat_x, mat_y, mat_s = cx1 + 20, cy1 + 44, 180
                canvas.draw_rect(mat_x, mat_y, mat_s, mat_s, color=qr_mat, thickness=-1)
                canvas.draw_image(mat_x + 8, mat_y + 8, qr_img)
                self._draw_line_safe(canvas, cx1 + 16, cy1 + 236, cx1 + cw - 16, cy1 + 236, color=line_dim, thickness=1)
                canvas.draw_string(cx1 + 18, cy1 + 246, f"营业  {(view.business_hours or '09:00-21:00')[:13]}", color=muted, scale=0.70)
            else:
                canvas.draw_string(cx1 + 20, cy1 + 22, "STORE INFO", color=gold, scale=0.68)
                canvas.draw_string(cx1 + 20, cy1 + 48, "门店信息", color=ivory, scale=1.02)
                self._draw_line_safe(canvas, cx1 + 20, cy1 + 92, cx1 + cw - 20, cy1 + 92, color=line_dim, thickness=1)
                canvas.draw_string(cx1 + 20, cy1 + 110, "营业时间", color=subtle, scale=0.72)
                canvas.draw_string(cx1 + 20, cy1 + 136, (view.business_hours or "09:00 - 21:00")[:14], color=ivory, scale=0.84)
                canvas.draw_string(cx1 + 20, cy1 + 186, "当前状态", color=subtle, scale=0.72)
                canvas.draw_string(cx1 + 20, cy1 + 214, mode_label, color=gold_bright if not is_closed else muted, scale=0.98)
                self._draw_line_safe(canvas, cx1 + 20, cy1 + 266, cx1 + cw - 20, cy1 + 266, color=line_dim, thickness=1)

            # 右侧卡片底部「营业 / 打烊」触屏按钮（8 秒内二次点击确认直接执行，不走语音口令）
            if upper_mode == "STANDBY":
                if view.shop_mode_confirm in ("open_shop", "close_shop"):
                    confirm_text = "再点确认营业" if view.shop_mode_confirm == "open_shop" else "再点确认闭店"
                    canvas.draw_rect(sx1, sy1, sx2 - sx1, sy2 - sy1, color=gold_bright, thickness=-1)
                    canvas.draw_string(sx1 + 26, sy1 + 12, confirm_text, color=dark_text, scale=0.84)
                elif is_closed:
                    canvas.draw_rect(sx1, sy1, sx2 - sx1, sy2 - sy1, color=gold, thickness=-1)
                    canvas.draw_string(sx1 + 36, sy1 + 12, mode_btn_text, color=dark_text, scale=0.84)
                else:
                    canvas.draw_rect(sx1, sy1, sx2 - sx1, sy2 - sy1, color=btn_dim_bg, thickness=-1)
                    canvas.draw_rect(sx1, sy1, sx2 - sx1, sy2 - sy1, color=gold, thickness=1)
                    canvas.draw_string(sx1 + 36, sy1 + 12, mode_btn_text, color=gold_bright, scale=0.84)
            else:
                canvas.draw_rect(sx1, sy1, sx2 - sx1, sy2 - sy1, color=btn_dim_bg, thickness=-1)
                canvas.draw_rect(sx1, sy1, sx2 - sx1, sy2 - sy1, color=border_card, thickness=1)
                canvas.draw_string(sx1 + 42, sy1 + 12, mode_label, color=muted, scale=0.80)

        # 5. 极简底栏 (y=434..480)
        self._draw_line_safe(canvas, 0, 434, self.width, 434, color=line_dim, thickness=1)
        footer_text = f"{view.ip_address}  |  今日已接待 {view.today_visitors} 位"
        canvas.draw_string(28, 448, footer_text, color=subtle, scale=0.72)

        ex1, ey1, ex2, ey2 = HITBOX_EXIT
        canvas.draw_rect(ex1, ey1, ex2 - ex1, ey2 - ey1, color=border_card, thickness=1)
        canvas.draw_string(ex1 + 20, ey1 + 6, "退出", color=muted, scale=0.72)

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
