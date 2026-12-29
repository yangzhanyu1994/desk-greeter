"""O5 Harness 子进程生命周期监督器。

核心约束（松果 CAM 1GB RAM / 硬件独占）：
1. 拉起 o5-harness-rs 前必须先释放摄像头（cam.close() + 删除引用 + gc.collect() + 等待 0.4s）。
2. 实时监控 o5_harness_rs.log：
   - 发现 401 / 未绑定 等鉴权异常，立即平滑退出并标记需要 ERROR_RECOVER；
   - 静音/无活动时长 >= idle_timeout（默认 35s），自动发送 SIGTERM；
   - 单次会话总时长 >= max_duration（默认 180s），强制结束；
3. 支持 request_end_session(summary, delay=3.0)：延时 3s 让送客语音播完再 SIGTERM，
   超时升级 SIGKILL，始终 wait() 回收防止僵尸进程。
4. 退出后等待冷却 cooldown_seconds（默认 5s），再触发回调记录日志并执行 pending_sync。
"""

from __future__ import annotations

from dataclasses import dataclass
import gc
import os
from pathlib import Path
import re
import signal
import subprocess
import threading
import time
from typing import Any, Callable, List, Optional, Sequence


DEFAULT_O5_BINARY = "/maixapp/modelbest/current/apps/map_omni_cam2/o5-harness-rs"
DEFAULT_O5_LOG_PATH = "/maixapp/modelbest/current/apps/map_omni_cam2/o5_harness_rs.log"

AUTH_ERROR_CODE_RE = re.compile(
    r"(?:\bhttp[/\d.\s]*|\bstatus[=:\s]*|\bcode[=:\s]*|\berror[=:\s]*)(?:401|403)\b"
    r"|\b401\s+unauthorized\b"
    r"|\b403\s+forbidden\b",
    re.IGNORECASE,
)

AUTH_ERROR_KEYWORDS = (
    "unauthorized",
    "forbidden",
    "未绑定",
    "invalid api key",
    "invalid_api_key",
    "auth failed",
    "authentication failed",
)

HEARTBEAT_LOG_MARKERS = (
    "hwref: stats",
    "[perf]",
    "[timing]",
)


def _has_non_heartbeat_activity(text: str) -> bool:
    """判断日志增量是否包含除周期性心跳统计外的真实对话/工具活动。"""
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if any(marker in stripped for marker in HEARTBEAT_LOG_MARKERS):
            continue
        return True
    return False


@dataclass
class O5SupervisorConfig:
    """O5 监督器参数配置。"""

    binary_path: str = DEFAULT_O5_BINARY
    args: tuple[str, ...] = ("--headless",)
    log_path: str = DEFAULT_O5_LOG_PATH
    idle_timeout: float = 35.0
    max_duration: float = 180.0
    camera_release_wait: float = 0.4
    terminate_timeout: float = 5.0
    cooldown_seconds: float = 5.0
    post_exit_wait: float = 0.3
    poll_interval: float = 0.25
    default_end_delay: float = 3.0


@dataclass
class SessionResult:
    """单次 O5 会话执行结果。"""

    trigger_type: str
    started_at: float
    ended_at: float
    duration_sec: float
    end_reason: str
    summary: str = ""
    exit_code: Optional[int] = None
    error_message: str = ""
    needs_error_recover: bool = False

    def to_dict(self) -> dict[str, Any]:
        """转换为适合写入数据库或日志的字典。"""
        return {
            "trigger_type": self.trigger_type,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_sec": round(self.duration_sec, 2),
            "end_reason": self.end_reason,
            "summary": self.summary,
            "exit_code": self.exit_code,
            "error_message": self.error_message,
            "needs_error_recover": self.needs_error_recover,
        }


def release_camera(
    cam: Any,
    *,
    wait_seconds: float = 0.4,
    sleeper: Callable[[float], None] = time.sleep,
) -> None:
    """按硬件独占要求释放摄像头资源：close() -> del -> gc.collect() -> 等待。"""
    if cam is not None:
        close_fn = getattr(cam, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass
        del cam
    gc.collect()
    if wait_seconds > 0:
        sleeper(wait_seconds)


def detect_auth_error(text: str) -> Optional[str]:
    """检测日志片段中是否包含明确的 401/403 或未绑定等鉴权错误。

    采用带词边界与上下文的正则，避免把时间戳（如 14:03:00）或耗时（403ms）误判为鉴权异常。
    """
    if not text:
        return None
    code_match = AUTH_ERROR_CODE_RE.search(text)
    if code_match is not None:
        return f"auth_error:{code_match.group(0).strip().lower()}"
    lowered = text.lower()
    for keyword in AUTH_ERROR_KEYWORDS:
        if keyword in lowered:
            return f"auth_error:{keyword}"
    return None


def _default_cleanup_stale(binary_path: str) -> int:
    """启动前尝试清理残留的旧 o5-harness-rs 进程（排除自身）。"""
    exe_name = os.path.basename(binary_path) or "o5-harness-rs"
    own_pid = os.getpid()
    killed = 0
    try:
        out = subprocess.check_output(
            ["pgrep", "-f", exe_name],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        )
    except Exception:
        return 0

    for line in out.splitlines():
        line = line.strip()
        if not line.isdigit():
            continue
        pid = int(line)
        if pid == own_pid:
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            killed += 1
        except OSError:
            continue

    if killed > 0:
        time.sleep(0.3)
        for line in out.splitlines():
            line = line.strip()
            if not line.isdigit():
                continue
            pid = int(line)
            if pid == own_pid:
                continue
            try:
                os.kill(pid, 0)
            except OSError:
                continue
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    return killed


def _default_subprocess_factory(cmd: Sequence[str], **kwargs: Any) -> subprocess.Popen:
    """默认子进程启动工厂，使用独立进程组以便可靠回收。"""
    popen_kwargs: dict[str, Any] = {
        "stdout": kwargs.get("stdout", subprocess.DEVNULL),
        "stderr": kwargs.get("stderr", subprocess.DEVNULL),
        "start_new_session": True,
    }
    cwd = kwargs.get("cwd")
    if cwd:
        popen_kwargs["cwd"] = cwd
    return subprocess.Popen(list(cmd), **popen_kwargs)


class O5Supervisor:
    """O5 Harness 子进程监督器。

    所有外部依赖（subprocess_factory、clock、sleeper、回调）均可注入，
    以便在电脑端用纯单元测试完整验证时序、超时与资源释放顺序。
    """

    def __init__(
        self,
        config: Optional[O5SupervisorConfig] = None,
        *,
        subprocess_factory: Optional[Callable[..., Any]] = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        sleeper: Callable[[float], None] = time.sleep,
        release_camera_cb: Optional[Callable[[], None]] = None,
        cleanup_stale_cb: Optional[Callable[[str], int]] = None,
        on_session_end: Optional[Callable[[SessionResult], None]] = None,
        on_sync_pending: Optional[Callable[[], None]] = None,
        on_tick: Optional[Callable[[float], None]] = None,
        log_fn: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.config = config if config is not None else O5SupervisorConfig()
        self._subprocess_factory = subprocess_factory or _default_subprocess_factory
        self._using_default_factory = subprocess_factory is None
        self._clock = clock
        self._wall_clock = wall_clock
        self._sleeper = sleeper
        self._release_camera_cb = release_camera_cb
        self._cleanup_stale_cb = cleanup_stale_cb or _default_cleanup_stale
        self._on_session_end = on_session_end
        self._on_sync_pending = on_sync_pending
        self._on_tick = on_tick
        self._log_fn = log_fn or (lambda msg: None)
        self._log_fp: Any = None

        self._lock = threading.Lock()
        self._proc: Any = None
        self._active = False
        self._stop_requested = False

        self._trigger_type = "unknown"
        self._session_start_mono = 0.0
        self._session_start_wall = 0.0
        self._last_activity_mono = 0.0
        self._log_offset = 0
        self._log_last_mtime: Optional[float] = None
        self._log_last_size: Optional[int] = None

        self._pending_end_at: Optional[float] = None
        self._pending_end_reason = ""
        self._pending_summary = ""
        self._error_message = ""
        self._needs_error_recover = False

    @property
    def is_active(self) -> bool:
        """当前是否有 O5 会话正在运行。"""
        with self._lock:
            return self._active

    def build_command(self) -> List[str]:
        """构建启动 o5-harness-rs 的命令行列表。"""
        return [self.config.binary_path, *self.config.args]

    def note_activity(self) -> None:
        """店长电话等待计入活动；不延长硬上限，也不覆盖主动退出。"""
        with self._lock:
            if self._active and self._pending_end_at is None:
                self._last_activity_mono = self._clock()

    def resume_on_customer_activity(self) -> None:
        """只有新顾客请求能撤销延时送客，心跳、播报日志及电话轮询均不能。"""
        with self._lock:
            if self._stop_requested or not self._active:
                return
            if self._pending_end_reason == "end_session_tool":
                self._pending_end_at = None
                self._pending_end_reason = ""
                self._pending_summary = ""
            self._last_activity_mono = self._clock()

    def request_end_session(
        self,
        summary: str = "",
        delay: Optional[float] = None,
        *,
        reason: str = "end_session_tool",
    ) -> bool:
        """请求平滑结束当前 O5 会话（默认延时 3.0s 让送客语音播完）。"""
        now = self._clock()
        wait_delay = self.config.default_end_delay if delay is None else max(0.0, float(delay))
        with self._lock:
            if not self._active and self._proc is None:
                return False
            self._pending_summary = str(summary or "")
            self._pending_end_reason = reason
            target = now + wait_delay
            if self._pending_end_at is None or target < self._pending_end_at:
                self._pending_end_at = target
            self._log_fn(
                f"收到结束会话请求: reason={reason}, delay={wait_delay:.1f}s"
            )
            return True

    def request_stop(self, reason: str = "user_exit") -> None:
        """立即请求中断当前会话（例如用户在屏幕上点击退出或收到 SIGTERM）。"""
        with self._lock:
            self._stop_requested = True
            self._pending_end_reason = reason
            self._pending_end_at = self._clock()

    def _reset_log_cursor(self) -> None:
        """初始化日志文件偏移量，避免误读上一轮历史日志。"""
        path = Path(self.config.log_path)
        try:
            stat = path.stat()
            self._log_offset = stat.st_size
            self._log_last_mtime = stat.st_mtime
            self._log_last_size = stat.st_size
        except OSError:
            self._log_offset = 0
            self._log_last_mtime = None
            self._log_last_size = None

    def _inspect_log(self, now: float) -> Optional[str]:
        """读取日志增量，更新活动时间并检测鉴权异常。"""
        path = Path(self.config.log_path)
        try:
            stat = path.stat()
        except OSError:
            return None

        changed = False
        if self._log_last_mtime is None or stat.st_mtime > self._log_last_mtime:
            changed = True
        if self._log_last_size is None or stat.st_size != self._log_last_size:
            changed = True

        # 处理日志被截断/覆盖写的情况
        if stat.st_size < self._log_offset or (changed and stat.st_size == self._log_offset and stat.st_size > 0):
            self._log_offset = 0

        new_text = ""
        if stat.st_size > self._log_offset:
            max_chunk_bytes = 64 * 1024
            try:
                unread = stat.st_size - self._log_offset
                with path.open("rb") as f:
                    if unread > max_chunk_bytes:
                        # 防止报错刷屏导致单次读入过大占用 1GB RAM 设备内存
                        f.seek(stat.st_size - max_chunk_bytes)
                        chunk = f.read(max_chunk_bytes)
                    else:
                        f.seek(self._log_offset)
                        chunk = f.read(unread)
                self._log_offset = stat.st_size
                new_text = chunk.decode("utf-8", errors="ignore")
            except OSError:
                new_text = ""

        self._log_last_mtime = stat.st_mtime
        self._log_last_size = stat.st_size

        # 仅当日志出现非心跳真实事件（或文件变动但无法读取内容时）才刷新活动时间戳，
        # 避免 o5-harness-rs 每 5 秒心跳统计让 35 秒静音自动退待机失效
        if new_text:
            if _has_non_heartbeat_activity(new_text):
                self._last_activity_mono = now
        elif changed and stat.st_size == 0:
            self._last_activity_mono = now

        if new_text:
            auth_err = detect_auth_error(new_text)
            if auth_err is not None:
                return auth_err
        return None

    def _terminate_process(self, proc: Any) -> Optional[int]:
        """平滑发送 SIGTERM -> 等待 -> 超时 SIGKILL -> wait() 防僵尸进程。"""
        if proc is None:
            return None

        exit_code = proc.poll()
        if exit_code is not None:
            try:
                return proc.wait(timeout=0.5)
            except Exception:
                return exit_code

        try:
            proc.terminate()
        except Exception:
            try:
                proc.send_signal(signal.SIGTERM)
            except Exception:
                pass

        try:
            return proc.wait(timeout=max(0.1, self.config.terminate_timeout))
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                return proc.wait(timeout=2.0)
            except Exception:
                return proc.poll()

    def _prepare_hardware_and_launch(self, trigger_type: str) -> Any:
        """执行硬件释放、旧进程清理并启动 O5 子进程。"""
        if self._release_camera_cb is not None:
            self._release_camera_cb()
        # 强制垃圾回收并等待硬件驱动释放，防止拉起 O5 时设备忙报错
        gc.collect()
        if self.config.camera_release_wait > 0:
            self._sleeper(self.config.camera_release_wait)

        if self._cleanup_stale_cb is not None:
            try:
                cleaned = self._cleanup_stale_cb(self.config.binary_path)
                if cleaned:
                    self._log_fn(f"已清理残留 O5 进程数量: {cleaned}")
            except Exception as exc:
                self._log_fn(f"清理残留 O5 进程失败: {exc}")

        self._reset_log_cursor()
        now = self._clock()
        wall_now = self._wall_clock()
        with self._lock:
            self._trigger_type = trigger_type
            self._session_start_mono = now
            self._session_start_wall = wall_now
            self._last_activity_mono = now
            self._pending_end_at = None
            self._pending_end_reason = ""
            self._pending_summary = ""
            self._error_message = ""
            self._needs_error_recover = False
            self._stop_requested = False

        cmd = self.build_command()
        self._log_fn(f"启动 O5 子进程: {' '.join(cmd)}")
        if self._using_default_factory:
            bin_path = Path(self.config.binary_path)
            bin_parent = bin_path.parent
            # OTA 解包后的 o5-* 二进制默认为 0644，启动前补齐可执行权限
            for exe in (bin_path, bin_parent / "o5-hwref-capture", bin_parent / "o5-axera-capture"):
                try:
                    if exe.is_file() and (exe.stat().st_mode & 0o111) != 0o111:
                        exe.chmod(exe.stat().st_mode | 0o755)
                except OSError:
                    pass
            cwd_arg = str(bin_parent) if bin_parent.is_dir() else None
            log_fp = None
            try:
                log_path = Path(self.config.log_path)
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_fp = log_path.open("ab")
            except OSError as exc:
                self._log_fn(f"无法打开 O5 日志文件用于重定向 ({self.config.log_path}): {exc}")
                log_fp = None
            self._log_fp = log_fp
            stdout_arg = log_fp if log_fp is not None else subprocess.DEVNULL
            stderr_arg = log_fp if log_fp is not None else subprocess.DEVNULL
            proc = self._subprocess_factory(cmd, cwd=cwd_arg, stdout=stdout_arg, stderr=stderr_arg)
        else:
            proc = self._subprocess_factory(cmd)
        with self._lock:
            self._proc = proc
            self._active = True
        return proc

    def evaluate_once(self, now: Optional[float] = None) -> Optional[str]:
        """评估当前会话一次，返回需要终止的原因；继续运行则返回 None。"""
        ts = self._clock() if now is None else float(now)
        with self._lock:
            proc = self._proc
            if proc is None:
                return "process_missing"
            if self._stop_requested:
                return self._pending_end_reason or "user_exit"
            start_mono = self._session_start_mono

        # 检查子进程是否已自行退出
        if proc.poll() is not None:
            auth_err = self._inspect_log(ts)
            if auth_err is not None:
                with self._lock:
                    self._error_message = auth_err
                    self._needs_error_recover = True
                return "auth_error"
            return "process_exited"

        # 实时检查日志活动与鉴权报错
        auth_err = self._inspect_log(ts)
        if auth_err is not None:
            with self._lock:
                self._error_message = auth_err
                self._needs_error_recover = True
            return "auth_error"

        # 检查延时结束会话请求（如 end_session 工具触发的 3s 送客延迟）
        with self._lock:
            if self._pending_end_at is not None and ts >= self._pending_end_at:
                return self._pending_end_reason or "end_session_tool"

        # 检查单次会话硬上限
        if self.config.max_duration > 0 and (ts - start_mono) >= self.config.max_duration:
            return "max_duration"

        # 检查静音/无活动超时
        with self._lock:
            last_activity = self._last_activity_mono
        if self.config.idle_timeout > 0 and (ts - last_activity) >= self.config.idle_timeout:
            return "idle_timeout"

        return None

    def run_session(self, trigger_type: str = "vision_auto") -> SessionResult:
        """完整运行一次 O5 会话：释放摄像头 -> 启动 -> 监控 -> 回收 -> 冷却 -> 回调。"""
        try:
            proc = self._prepare_hardware_and_launch(trigger_type)
        except Exception as exc:
            now = self._wall_clock()
            result = SessionResult(
                trigger_type=trigger_type,
                started_at=now,
                ended_at=now,
                duration_sec=0.0,
                end_reason="launch_error",
                error_message=str(exc),
                needs_error_recover=True,
            )
            self._finalize_callbacks(result)
            return result

        end_reason = "unknown"
        while True:
            decision = self.evaluate_once()
            if decision is not None:
                end_reason = decision
                break
            if self._on_tick is not None:
                try:
                    self._on_tick(self._clock())
                except Exception as exc:
                    self._log_fn(f"O5 会话 on_tick 回调异常: {exc}")
            if self.config.poll_interval > 0:
                self._sleeper(self.config.poll_interval)

        exit_code = self._terminate_process(proc)
        if self._log_fp is not None:
            try:
                self._log_fp.flush()
                self._log_fp.close()
            except Exception:
                pass
            self._log_fp = None
        ended_mono = self._clock()
        ended_wall = self._wall_clock()

        with self._lock:
            duration = max(0.0, ended_mono - self._session_start_mono)
            summary = self._pending_summary
            error_msg = self._error_message
            needs_recover = self._needs_error_recover
            if end_reason == "process_exited" and exit_code not in (None, 0):
                needs_recover = True
                error_msg = f"O5 子进程异常退出，退出码 {exit_code}"
            started_wall = self._session_start_wall
            self._proc = None
            self._active = False
            self._pending_end_at = None

        result = SessionResult(
            trigger_type=trigger_type,
            started_at=started_wall,
            ended_at=ended_wall,
            duration_sec=duration,
            end_reason=end_reason,
            summary=summary,
            exit_code=exit_code,
            error_message=error_msg,
            needs_error_recover=needs_recover,
        )

        # 确认进程退出后做极短硬件回收缓冲，立即交还待机屏并由 GuardStateMachine 控制自动唤醒冷却
        if self.config.post_exit_wait > 0:
            self._sleeper(self.config.post_exit_wait)

        self._finalize_callbacks(result)
        return result

    def _finalize_callbacks(self, result: SessionResult) -> None:
        """会话结束后记录日志并执行延迟同步回调。"""
        if self._on_session_end is not None:
            try:
                self._on_session_end(result)
            except Exception as exc:
                self._log_fn(f"会话结束回调异常: {exc}")
        if self._on_sync_pending is not None:
            try:
                self._on_sync_pending()
            except Exception as exc:
                self._log_fn(f"执行 pending_sync 回调异常: {exc}")
