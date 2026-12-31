"""DeskGreeter 板端守门状态机与近距人形防误触检测器。

本模块为纯 Python 标准库实现，零硬件依赖，便于在电脑端进行单元测试。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import time
from typing import Callable, Optional, Sequence, Union


class GuardState(str, Enum):
    """守门运行状态枚举。"""

    BOOT = "BOOT"
    STANDBY = "STANDBY"
    HANDOFF_ACTIVE = "HANDOFF_ACTIVE"
    ACTIVE = "ACTIVE"
    HANDOFF_STANDBY = "HANDOFF_STANDBY"
    ERROR_RECOVER = "ERROR_RECOVER"


def compute_box_ratio(
    box_width: float,
    box_height: float,
    frame_width: float,
    frame_height: float,
) -> float:
    """计算检测框面积占画面总面积的比例。"""
    if frame_width <= 0 or frame_height <= 0:
        return 0.0
    if box_width <= 0 or box_height <= 0:
        return 0.0
    return (float(box_width) * float(box_height)) / (float(frame_width) * float(frame_height))


@dataclass
class GuardConfig:
    """守门状态机与防误触参数配置。"""

    min_box_ratio: float = 0.12
    hold_seconds: float = 1.5
    max_missed_frames: int = 2
    cooldown_seconds: float = 5.0
    error_recover_seconds: float = 8.0
    leave_reset_seconds: float = 2.5


class PersonPresenceDetector:
    """近距人形停留检测器（含单帧/双帧抖动容错）。

    规则：
    - 画面中最大人形框面积占比 >= min_box_ratio 视为有效近距命中；
    - 连续停留时长 >= hold_seconds 才返回触发信号；
    - 停留期间允许最多 max_missed_frames 帧短暂丢检，避免检测器抖动导致反复重置。
    """

    def __init__(
        self,
        min_box_ratio: float = 0.12,
        hold_seconds: float = 1.5,
        max_missed_frames: int = 2,
    ) -> None:
        self.min_box_ratio = max(0.0, float(min_box_ratio))
        self.hold_seconds = max(0.0, float(hold_seconds))
        self.max_missed_frames = max(0, int(max_missed_frames))
        self.hold_started_at: Optional[float] = None
        self.missed_frames: int = 0
        self.current_ratio: float = 0.0

    def reset(self) -> None:
        """清空当前停留计时与抖动计数。"""
        self.hold_started_at = None
        self.missed_frames = 0
        self.current_ratio = 0.0

    @property
    def is_tracking(self) -> bool:
        """当前是否正在计时跟踪近距访客。"""
        return self.hold_started_at is not None

    def hold_elapsed(self, now: float) -> float:
        """返回当前已持续停留的秒数。"""
        if self.hold_started_at is None:
            return 0.0
        return max(0.0, float(now) - self.hold_started_at)

    def progress(self, now: float) -> float:
        """返回停留进度（0.0 到 1.0）。"""
        if self.hold_seconds <= 0.0:
            return 1.0 if self.is_tracking else 0.0
        return min(1.0, self.hold_elapsed(now) / self.hold_seconds)

    def update(
        self,
        box_ratios: Union[float, Sequence[float], None],
        now: float,
    ) -> bool:
        """输入当前帧的人形框面积占比，返回是否满足触发条件。"""
        if box_ratios is None:
            max_ratio = 0.0
        elif isinstance(box_ratios, (int, float)):
            max_ratio = max(0.0, float(box_ratios))
        else:
            max_ratio = max((max(0.0, float(r)) for r in box_ratios), default=0.0)

        self.current_ratio = max_ratio
        now = float(now)

        if max_ratio >= self.min_box_ratio:
            self.missed_frames = 0
            if self.hold_started_at is None:
                self.hold_started_at = now
            return (now - self.hold_started_at) >= self.hold_seconds

        # 未命中近距阈值：若已经在计时，先容忍少量丢帧抖动
        if self.hold_started_at is not None:
            self.missed_frames += 1
            if self.missed_frames > self.max_missed_frames:
                self.hold_started_at = None
                self.missed_frames = 0
        return False


class GuardStateMachine:
    """板端守门状态机。

    状态流转：
    BOOT -> STANDBY -> HANDOFF_ACTIVE -> ACTIVE -> HANDOFF_STANDBY -> STANDBY
    任意异常场景可进入 ERROR_RECOVER，展示提示后回到 STANDBY。
    """

    def __init__(
        self,
        config: Optional[GuardConfig] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config if config is not None else GuardConfig()
        self._clock = clock
        self.detector = PersonPresenceDetector(
            min_box_ratio=self.config.min_box_ratio,
            hold_seconds=self.config.hold_seconds,
            max_missed_frames=self.config.max_missed_frames,
        )
        now = self._clock()
        self.state: GuardState = GuardState.BOOT
        self.state_entered_at: float = now
        self.cooldown_until: float = 0.0
        self.error_until: float = 0.0
        self.last_trigger_type: Optional[str] = None
        self.last_error: str = ""
        self.session_started_at: Optional[float] = None
        self._require_leave: bool = False
        self._absence_since: Optional[float] = None

    def _now(self, now: Optional[float]) -> float:
        return self._clock() if now is None else float(now)

    def _set_state(self, new_state: GuardState, now: float) -> None:
        self.state = new_state
        self.state_entered_at = now

    def update_config(
        self,
        *,
        min_box_ratio: Optional[float] = None,
        hold_seconds: Optional[float] = None,
        max_missed_frames: Optional[int] = None,
        cooldown_seconds: Optional[float] = None,
        error_recover_seconds: Optional[float] = None,
    ) -> None:
        """热更新守门阈值参数，无需重启进程。"""
        if min_box_ratio is not None:
            self.config.min_box_ratio = max(0.0, float(min_box_ratio))
            self.detector.min_box_ratio = self.config.min_box_ratio
        if hold_seconds is not None:
            self.config.hold_seconds = max(0.0, float(hold_seconds))
            self.detector.hold_seconds = self.config.hold_seconds
        if max_missed_frames is not None:
            self.config.max_missed_frames = max(0, int(max_missed_frames))
            self.detector.max_missed_frames = self.config.max_missed_frames
        if cooldown_seconds is not None:
            self.config.cooldown_seconds = max(0.0, float(cooldown_seconds))
        if error_recover_seconds is not None:
            self.config.error_recover_seconds = max(0.0, float(error_recover_seconds))

    def mark_ready(self, now: Optional[float] = None) -> None:
        """启动自检完成后进入 STANDBY 待机态。"""
        ts = self._now(now)
        self.detector.reset()
        self.last_error = ""
        self._set_state(GuardState.STANDBY, ts)

    def in_cooldown(self, now: Optional[float] = None) -> bool:
        """当前是否处于自动唤醒冷却期内。"""
        ts = self._now(now)
        return ts < self.cooldown_until

    def cooldown_remaining(self, now: Optional[float] = None) -> float:
        """返回剩余冷却秒数。"""
        ts = self._now(now)
        return max(0.0, self.cooldown_until - ts)

    def process_detection(
        self,
        box_ratios: Union[float, Sequence[float], None],
        now: Optional[float] = None,
    ) -> Optional[str]:
        """处理一帧人形检测结果；满足条件时切换至 HANDOFF_ACTIVE 并返回触发类型。"""
        ts = self._now(now)
        if self.state != GuardState.STANDBY:
            return None
        if self.in_cooldown(ts):
            self.detector.reset()
            return None

        # 上一轮结束后若要求“人离开再进”，必须先连续无人近距遮挡 >= leave_reset_seconds 才解锁自动唤醒，
        # 避免人坐在机器前办公或顾客未离开时被每隔几秒无限循环唤醒。
        if self._require_leave:
            if box_ratios is None:
                max_ratio = 0.0
            elif isinstance(box_ratios, (int, float)):
                max_ratio = max(0.0, float(box_ratios))
            else:
                max_ratio = max((max(0.0, float(r)) for r in box_ratios), default=0.0)
            if max_ratio >= self.config.min_box_ratio:
                self._absence_since = None
                self.detector.reset()
                return None
            if self._absence_since is None:
                self._absence_since = ts
                return None
            if (ts - self._absence_since) < max(0.0, self.config.leave_reset_seconds):
                return None
            self._require_leave = False
            self._absence_since = None
            self.detector.reset()

        if self.detector.update(box_ratios, ts):
            self.detector.reset()
            self.last_trigger_type = "vision_auto"
            self._set_state(GuardState.HANDOFF_ACTIVE, ts)
            return "vision_auto"
        return None

    def request_manual_trigger(
        self,
        source: str = "touch_button",
        now: Optional[float] = None,
    ) -> bool:
        """处理触屏按钮或 Web 手动唤醒请求。

        手动触发允许跳过自动唤醒冷却期，保证访客主动点击立即响应。
        """
        ts = self._now(now)
        if self.state != GuardState.STANDBY:
            return False
        trigger = str(source).strip() or "touch_button"
        self.detector.reset()
        self.cooldown_until = 0.0
        self._require_leave = False
        self._absence_since = None
        self.last_trigger_type = trigger
        self._set_state(GuardState.HANDOFF_ACTIVE, ts)
        return True

    def mark_active(self, now: Optional[float] = None) -> None:
        """O5 Harness 拉起后进入 ACTIVE 会话态。"""
        ts = self._now(now)
        self.session_started_at = ts
        self._set_state(GuardState.ACTIVE, ts)

    def begin_handoff_standby(self, now: Optional[float] = None) -> None:
        """开始退出 O5 并回收硬件资源，进入 HANDOFF_STANDBY。"""
        ts = self._now(now)
        self._set_state(GuardState.HANDOFF_STANDBY, ts)

    def complete_standby(
        self,
        now: Optional[float] = None,
        *,
        enter_cooldown: bool = True,
        require_leave: bool = False,
    ) -> None:
        """完成 O5 退出与资源回收，回到 STANDBY 并开启冷却期。"""
        ts = self._now(now)
        self.detector.reset()
        self.session_started_at = None
        self._require_leave = bool(require_leave)
        self._absence_since = None
        if enter_cooldown and self.config.cooldown_seconds > 0:
            self.cooldown_until = ts + self.config.cooldown_seconds
        self._set_state(GuardState.STANDBY, ts)

    def enter_error_recover(
        self,
        reason: str = "",
        now: Optional[float] = None,
    ) -> None:
        """进入 ERROR_RECOVER 异常恢复态，界面展示扫码联系老板提示。"""
        ts = self._now(now)
        self.detector.reset()
        self.session_started_at = None
        self.last_error = str(reason or "unknown_error")
        self.error_until = ts + max(0.0, self.config.error_recover_seconds)
        self._set_state(GuardState.ERROR_RECOVER, ts)

    def tick(self, now: Optional[float] = None) -> GuardState:
        """周期性推进状态（用于 ERROR_RECOVER 到期自动回到 STANDBY）。"""
        ts = self._now(now)
        if self.state == GuardState.ERROR_RECOVER and ts >= self.error_until:
            self.last_error = ""
            self.cooldown_until = ts + max(0.0, self.config.cooldown_seconds)
            self._set_state(GuardState.STANDBY, ts)
        return self.state

    def snapshot(self, now: Optional[float] = None) -> dict:
        """输出用于 Web 管理台与 UI 的状态快照。"""
        ts = self._now(now)
        return {
            "state": self.state.value,
            "is_active": self.state in (GuardState.HANDOFF_ACTIVE, GuardState.ACTIVE, GuardState.HANDOFF_STANDBY),
            "last_trigger_type": self.last_trigger_type,
            "last_error": self.last_error,
            "cooldown_remaining": round(self.cooldown_remaining(ts), 2),
            "current_box_ratio": round(self.detector.current_ratio, 4),
            "hold_progress": round(self.detector.progress(ts), 2),
            "min_box_ratio": self.config.min_box_ratio,
            "hold_seconds": self.config.hold_seconds,
            "cooldown_seconds": self.config.cooldown_seconds,
        }
