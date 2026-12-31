"""DeskGreeter 板端主入口。

整合：
- greeter.storage（SQLite 本地四表）
- greeter.presets（4 套行业预设）
- greeter.notifier（飞书/企微/钉钉/通用 Webhook 推送）
- greeter.o5_config_gen（o5_config.json 安全合成与 pending_sync）
- greeter.web_server（后台线程启动 :8088 管理台与 5 个 HTTP 工具）
- greeter.guard_logic（近距人形防误触守门状态机）
- greeter.supervisor（o5-harness-rs 生命周期与硬件独占释放）
- greeter.board_ui（640x480 MaixPy 迎宾待机触屏 UI）
- OTA 防打断 busy 锁（/maixapp/modelbest/run/busy）与 SIGINT/SIGTERM/atexit 清理
"""

from __future__ import annotations

import argparse
import atexit
import hashlib
from pathlib import Path
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Optional

from greeter import aqara_mcp, o5_config_gen, ocr_importer, presets, voice_wake
from greeter.board_ui import BoardUI, BoardViewState, has_maix, hit_test
from greeter.guard_logic import GuardConfig, GuardState, GuardStateMachine, compute_box_ratio
from greeter.notifier import Notifier
from greeter.storage import GreeterStorage
from greeter.supervisor import (
    DEFAULT_O5_BINARY,
    DEFAULT_O5_LOG_PATH,
    O5Supervisor,
    O5SupervisorConfig,
    SessionResult,
    release_camera,
)
from greeter.web_server import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    WebAppContext,
    create_web_server,
)


DEFAULT_BUSY_LOCK_PATH = "/maixapp/modelbest/run/busy"
DEFAULT_DETECTOR_MODEL = "/root/models/yolo11n.mud"


def resolve_detector_model(
    configured_path: str,
    models_dir: str = "/root/models",
) -> Optional[str]:
    """解析可用的人形检测 .mud 模型路径，按 YOLO11n -> YOLO11 -> YOLOv8n -> YOLOv5s -> 任意 YOLO 自动探测。"""
    if configured_path and Path(configured_path).is_file():
        return configured_path
    root = Path(models_dir)
    if not root.is_dir():
        return None
    patterns = ("yolo11n*.mud", "yolo11*.mud", "yolov8n*.mud", "yolov5s*.mud", "yolo*.mud")
    for pat in patterns:
        matches = sorted(str(p) for p in root.glob(pat) if p.is_file())
        if matches:
            return matches[0]
    return None


def _load_detector(nn_mod: Any, model_path: str, log_fn: Any = None) -> Any:
    """按模型文件名自动选择 nn.YOLO11 / nn.YOLOv8 / nn.YOLOv5 并安全回退。"""
    name = Path(model_path).name.lower()
    if "yolo11" in name:
        order = ("YOLO11", "YOLOv8", "YOLOv5")
    elif "yolov8" in name:
        order = ("YOLOv8", "YOLO11", "YOLOv5")
    else:
        order = ("YOLOv5", "YOLO11", "YOLOv8")

    last_exc: Optional[Exception] = None
    for cls_name in order:
        cls = getattr(nn_mod, cls_name, None)
        if cls is None:
            continue
        try:
            det = cls(model=model_path)
            if callable(log_fn):
                log_fn(f"已加载人形检测模型: {model_path} ({cls_name})")
            return det
        except Exception as exc:
            last_exc = exc
            continue
    if callable(log_fn):
        log_fn(f"警告: 加载人形检测模型失败 ({model_path}): {last_exc}")
    return None


def _is_pid_alive(pid: int) -> bool:
    """检查指定 PID 的进程是否仍然存活。"""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _is_busy_holder_alive(pid: int) -> bool:
    """检查 busy 锁记录的 PID 是否仍为有效持锁进程（防范断电重启后 PID 复用撞号）。"""
    if not _is_pid_alive(pid):
        return False
    cmdline_path = Path(f"/proc/{pid}/cmdline")
    if cmdline_path.is_file():
        try:
            cmdline = cmdline_path.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore").lower()
            if cmdline.strip():
                holder_tokens = ("desk_greeter", "main.py", "o5-harness", "o5_harness", "modelbest", "ota", "python")
                return any(tok in cmdline for tok in holder_tokens)
        except OSError:
            return True
    return True


class BusyLock:
    """OTA 防打断锁管理器。

    仅原子写入自身 PID；清理时校验锁文件内容是否仍为自身 PID，
    绝不强行删除未知活跃进程持有的锁。
    """

    def __init__(self, path: str | Path = DEFAULT_BUSY_LOCK_PATH) -> None:
        self.path = Path(path)
        self.pid = os.getpid()
        self.acquired = False

    def acquire(self) -> tuple[bool, str]:
        """尝试原子获取 busy 锁。"""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return False, f"无法创建锁目录 {self.path.parent}: {exc}"

        if self.path.exists():
            try:
                raw = self.path.read_text(encoding="utf-8").strip()
                existing_pid = int(raw) if raw.isdigit() else -1
            except OSError as exc:
                return False, f"无法读取现有锁文件: {exc}"

            if existing_pid == self.pid:
                self.acquired = True
                return True, "already_owned"
            if existing_pid > 0 and _is_busy_holder_alive(existing_pid):
                return False, f"锁文件被活跃进程占用 (pid={existing_pid})"

        # 原子写入临时文件后替换（使用唯一临时文件名）
        tmp_path = self.path.with_name(f".{self.path.name}.{self.pid}.tmp")
        try:
            fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
            try:
                payload = f"{self.pid}\n".encode("ascii")
                os.write(fd, payload)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(str(tmp_path), str(self.path))
            self.acquired = True
            return True, "acquired"
        except OSError as exc:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            return False, f"写入锁文件失败: {exc}"

    def release(self) -> bool:
        """仅当锁文件内容为自身 PID 时才清理锁文件。"""
        if not self.acquired:
            return False
        try:
            if self.path.exists():
                raw = self.path.read_text(encoding="utf-8").strip()
                if raw == str(self.pid):
                    self.path.unlink()
                    self.acquired = False
                    return True
                # 锁已被其他进程接管，不强删
                self.acquired = False
                return False
        except OSError:
            self.acquired = False
            return False
        self.acquired = False
        return True


def get_local_ip() -> str:
    """获取本机局域网 IP（不发出真实网络流量）。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


def _parse_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_int(value: Any, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _parse_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raw = str(value).strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def _read_settings(storage: GreeterStorage) -> dict[str, str]:
    """统一读取全部店铺设置。"""
    if hasattr(storage, "get_all_settings"):
        return dict(storage.get_all_settings() or {})
    if hasattr(storage, "get_settings"):
        return dict(storage.get_settings() or {})
    return {}


def _escape_launcher_supervision() -> bool:
    """从桌面 launcher.service 启动时先将自身移出其 cgroup，避免拉起 o5-harness-rs 后被 systemd 连带 SIGTERM 杀掉。"""
    try:
        cgroup_file = Path("/proc/self/cgroup")
        if not cgroup_file.is_file() or "launcher.service" not in cgroup_file.read_text(encoding="utf-8", errors="ignore"):
            return False
        Path("/sys/fs/cgroup/cgroup.procs").write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        return False
    try:
        os.setsid()
    except OSError:
        pass
    try:
        subprocess.run(
            ["pkill", "-9", "-f", "launcher_daemon"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
        )
    except Exception:
        pass
    return True


def _restore_launcher_service() -> None:
    """DeskGreeter 退出并释放硬件后，恢复系统桌面 launcher.service。"""
    try:
        subprocess.Popen(
            ["systemctl", "start", "launcher.service"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


class DeskGreeterApp:
    """DeskGreeter 板端应用主控制器。"""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.data_dir = Path(args.data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "greeter.db"
        self.qr_path = self.data_dir / "owner_qr.png"

        self.storage = GreeterStorage(self.db_path)
        self.storage.init_db()
        self.notifier = Notifier()

        settings = _read_settings(self.storage)
        self.guard = GuardStateMachine(
            GuardConfig(
                min_box_ratio=_parse_float(settings.get("min_box_ratio"), 0.12),
                hold_seconds=_parse_float(settings.get("hold_seconds"), 1.5),
                max_missed_frames=_parse_int(settings.get("max_missed_frames"), 2),
                cooldown_seconds=_parse_float(settings.get("cooldown_seconds"), 5.0),
            )
        )

        self._stop_event = threading.Event()
        self._light_lock = threading.Lock()
        self._active_session_id: Optional[int] = None
        self._auto_wake_enabled: bool = _parse_bool(settings.get("auto_wake_enabled"), True)
        self._voice_wake_enabled: bool = _parse_bool(settings.get("voice_wake_enabled"), True)
        self._last_active_tick_ui: float = 0.0
        self._last_active_matched_key: str = ""
        self._shop_confirm_action: str = ""
        self._shop_confirm_until: float = 0.0
        self._shop_notice_text: str = ""
        self._shop_notice_until: float = 0.0
        self._shop_exec_busy: bool = False
        self._escaped_launcher: bool = False
        self._cam: Any = None
        self._detector: Any = None
        self._disp: Any = None
        self._ts: Any = None
        self._ui = BoardUI(data_dir=self.data_dir)

        self.o5_config_path = args.o5_config or (
            str(self.data_dir / "o5_config.preview.json")
            if args.dry_run
            else o5_config_gen.DEFAULT_TARGET_PATH
        )

        self.supervisor = O5Supervisor(
            O5SupervisorConfig(
                binary_path=args.o5_bin,
                log_path=args.o5_log,
                idle_timeout=_parse_float(settings.get("idle_timeout"), 35.0),
                max_duration=_parse_float(settings.get("max_duration"), 180.0),
                cooldown_seconds=_parse_float(settings.get("cooldown_seconds"), 5.0),
            ),
            release_camera_cb=self._release_camera_for_o5,
            on_session_end=self._handle_session_end,
            on_sync_pending=self._flush_pending_sync,
            on_tick=self._on_active_tick,
            log_fn=self._log,
        )

        self.web_context = WebAppContext(
            storage=self.storage,
            notifier=self.notifier,
            presets_module=presets,
            config_sync_fn=self._handle_config_sync,
            on_end_session=self._handle_web_end_session,
            on_customer_activity=self.supervisor.resume_on_customer_activity,
            on_catalog_matched=self._handle_catalog_matched,
            is_active_fn=lambda: self.guard.state in (
                GuardState.HANDOFF_ACTIVE,
                GuardState.ACTIVE,
                GuardState.HANDOFF_STANDBY,
            ),
            pending_sync_fn=lambda: o5_config_gen.is_pending_sync(self.storage),
            get_session_id_fn=lambda: self._active_session_id,
            data_dir=self.data_dir,
        )
        self.web_context.owner_relay.on_mic_mute = self._set_mic_mute
        self._voice_wake = voice_wake.VoiceWakeListener(
            wake_phrase=voice_wake.DEFAULT_WAKE_PHRASE,
            enabled=self._voice_wake_enabled and not args.dry_run,
            recognizer_fn=voice_wake.MapWakeRecognizer(
                api_key_getter=self._resolve_map_api_key,
                base_url_getter=self._resolve_map_base_url,
            ),
            log_fn=self._log,
        )
        self.web_server = None
        self.busy_lock = BusyLock(args.busy_lock)

    def _resolve_map_api_key(self) -> str:
        """解析可用于短语音唤醒判别的面壁 MAP API Key（优先环境变量，其次设置与 o5_config）。"""
        env_key = os.environ.get("MODELBEST_API_KEY", "").strip()
        if env_key:
            return env_key
        try:
            settings = _read_settings(self.storage)
            key = str(settings.get("ocr_api_key") or "").strip()
            if key:
                return key
        except Exception:
            pass
        try:
            cfg = o5_config_gen._load_json_dict(self.o5_config_path) or {}
            fg = cfg.get("foreground") if isinstance(cfg.get("foreground"), dict) else {}
            return str(fg.get("apiKey") or cfg.get("apiKey") or "").strip()
        except Exception:
            return ""

    def _resolve_map_base_url(self) -> str:
        env_url = os.environ.get("MODELBEST_BASE_URL", "").strip()
        if env_url:
            return env_url
        try:
            settings = _read_settings(self.storage)
            url = str(settings.get("ocr_base_url") or "").strip()
            if url:
                return url
        except Exception:
            pass
        return ocr_importer.DEFAULT_MAP_BASE_URL

    def _set_mic_mute(self, muted: bool) -> None:
        """通过板端 ALSA 硬件开关 ADC MUTE 暂停/恢复麦克风收音（等待店长及播报回话期间防打断）。"""
        if not shutil.which("amixer"):
            return
        val = "on" if muted else "off"
        try:
            subprocess.run(
                ["amixer", "-q", "cset", "name=ADC MUTE", val],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                check=False,
            )
            self._log(f"硬件麦克风收音已{'暂停 (ADC MUTE=on)' if muted else '恢复 (ADC MUTE=off)'}")
        except Exception as exc:
            self._log(f"切换硬件麦克风静音失败: {exc}")

    def _log(self, msg: str) -> None:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        print(f"[DeskGreeter {ts}] {msg}", flush=True)

    def _refresh_thresholds_from_settings(self, settings: dict[str, Any]) -> None:
        self._auto_wake_enabled = _parse_bool(
            settings.get("auto_wake_enabled"), self._auto_wake_enabled
        )
        new_voice_wake = _parse_bool(
            settings.get("voice_wake_enabled"), self._voice_wake_enabled
        )
        if new_voice_wake != self._voice_wake_enabled:
            self._voice_wake_enabled = new_voice_wake
            if hasattr(self, "_voice_wake"):
                self._voice_wake.set_enabled(new_voice_wake)
        self.guard.update_config(
            min_box_ratio=_parse_float(settings.get("min_box_ratio"), self.guard.config.min_box_ratio),
            hold_seconds=_parse_float(settings.get("hold_seconds"), self.guard.config.hold_seconds),
            cooldown_seconds=_parse_float(settings.get("cooldown_seconds"), self.guard.config.cooldown_seconds),
        )
        self.supervisor.config.idle_timeout = _parse_float(
            settings.get("idle_timeout"), self.supervisor.config.idle_timeout
        )
        self.supervisor.config.max_duration = _parse_float(
            settings.get("max_duration"), self.supervisor.config.max_duration
        )
        self.supervisor.config.cooldown_seconds = _parse_float(
            settings.get("cooldown_seconds"), self.supervisor.config.cooldown_seconds
        )

    def _handle_config_sync(self, settings: dict[str, Any]) -> dict[str, Any]:
        self._refresh_thresholds_from_settings(settings)
        active = self.guard.state in (
            GuardState.HANDOFF_ACTIVE,
            GuardState.ACTIVE,
            GuardState.HANDOFF_STANDBY,
        )
        return o5_config_gen.safe_sync(
            active=active,
            settings=settings,
            target_path=self.o5_config_path,
            storage=self.storage,
        )

    def _flush_pending_sync(self) -> None:
        settings = _read_settings(self.storage)
        res = o5_config_gen.flush_pending_sync(
            active=False,
            settings=settings,
            target_path=self.o5_config_path,
            storage=self.storage,
        )
        if res.get("synced"):
            self.web_context.pending_sync = False
            self._log(f"已补刷 pending_sync 配置到 {self.o5_config_path}")

    def _handle_web_end_session(self, summary: str) -> None:
        self._log(f"收到 Web end_session 回调，3s 后退出 O5: summary={summary}")
        self.supervisor.request_end_session(summary=summary, delay=3.0)

    def _handle_session_end(self, result: SessionResult) -> None:
        self.web_context.owner_relay.cancel(self._active_session_id)
        self.web_context.set_pending_shop_action(None)
        self._set_mic_mute(False)
        self._log(
            f"O5 会话结束: reason={result.end_reason}, duration={result.duration_sec:.1f}s, "
            f"exit_code={result.exit_code}, recover={result.needs_error_recover}"
        )
        if self._active_session_id is not None:
            try:
                self.storage.end_session(
                    self._active_session_id,
                    end_reason=result.end_reason,
                    summary=result.summary or result.error_message,
                    duration_sec=result.duration_sec,
                )
            except Exception as exc:
                self._log(f"写入会话结束记录失败: {exc}")
            self._active_session_id = None

    def _release_camera_for_o5(self) -> None:
        cam = self._cam
        self._cam = None
        # 等待统一由 O5Supervisor 的 camera_release_wait (0.4s) 执行，避免双倍等待
        release_camera(cam, wait_seconds=0.0)

    def _on_active_tick(self, now: float) -> None:
        """O5 会话期间实时刷新识别到的商品展示并检测触屏退出按钮。"""
        if self._ts is not None:
            try:
                tx, ty, pressed = self._ts.read()
                if pressed and hit_test(tx, ty) == "exit":
                    self._log("会话中用户点击退出按钮，结束当前 O5 会话。")
                    self.web_context.owner_relay.cancel(self._active_session_id)
                    self.supervisor.request_stop(reason="touch_exit")
                    return
            except Exception:
                pass
        if now - self._last_active_tick_ui < 0.25:
            return
        self._last_active_tick_ui = now
        try:
            getter = getattr(self.web_context, "get_last_matched_item", None)
            matched = getter(max_age_sec=60.0) if callable(getter) else None
            key = (
                f"{matched.get('id')}|{matched.get('matched_at')}"
                if isinstance(matched, dict)
                else ""
            )
            waiting, notice = self.web_context.owner_relay.view()
            if waiting:
                self.supervisor.note_activity()
            if notice:
                key = f"owner:{waiting}:{notice}"
            if key != self._last_active_matched_key:
                self._last_active_matched_key = key
                settings = _read_settings(self.storage)
                shown = self._ui.show(self._disp, self._build_view_state(settings))
                if notice:
                    self._log(
                        f"屏幕已更新店长状态: waiting={waiting} notice={notice.splitlines()[0]} shown={shown}"
                    )
                elif isinstance(matched, dict):
                    self._log(
                        f"屏幕已展示识别商品: {matched.get('name')} ({matched.get('price')}) shown={shown}"
                    )
        except Exception as exc:
            self._log(f"刷新识别商品屏幕失败: {exc}")

    def _open_hardware(self) -> None:
        from maix import camera, display, nn, touchscreen  # type: ignore

        if self._disp is None:
            self._disp = display.Display()
        if self._ts is None:
            self._ts = touchscreen.TouchScreen()
        if self._detector is None:
            model_path = resolve_detector_model(self.args.detector_model)
            if model_path is None:
                self._log(
                    f"警告: 未找到人形检测模型 (configured={self.args.detector_model}, dir=/root/models)，"
                    "将仅支持手动触控/Web 唤醒。"
                )
            else:
                self._detector = _load_detector(nn, model_path, log_fn=self._log)
        if self._cam is None:
            w = self._detector.input_width() if self._detector is not None else 640
            h = self._detector.input_height() if self._detector is not None else 480
            self._cam = camera.Camera(w, h)

    def _close_hardware(self) -> None:
        if self._cam is not None:
            self._release_camera_for_o5()
        self._detector = None
        self._disp = None
        self._ts = None

    def _build_view_state(self, settings: dict[str, Any]) -> BoardViewState:
        stats = self.storage.get_today_stats()
        today_visitors = int(stats.get("sessions_count", stats.get("visitors", 0)) or 0)
        matched = None
        getter = getattr(self.web_context, "get_last_matched_item", None)
        if callable(getter):
            matched = getter(max_age_sec=60.0)
        waiting, notice = self.web_context.owner_relay.view()
        now_mono = time.monotonic()
        confirm_action = self._shop_confirm_action if now_mono < self._shop_confirm_until else ""
        if not confirm_action:
            self._shop_confirm_action = ""
        if not notice and now_mono < self._shop_notice_until and self._shop_notice_text:
            notice = self._shop_notice_text
        if notice:
            matched = None
        return BoardViewState(
            notice_text=notice,
            waiting_owner=waiting,
            shop_mode_confirm=confirm_action,
            shop_name=settings.get("shop_name") or "Aqara智能家居门店",
            status_badge=settings.get("shop_status") or settings.get("status_label") or "AI 接待员在线",
            welcome_text=settings.get("welcome_msg") or settings.get("welcome_message") or "走近或点击下方按钮，开始语音咨询。",
            business_hours=settings.get("open_hours") or settings.get("business_hours") or "09:00 - 21:00",
            wifi_name=settings.get("wifi_ssid") or settings.get("wifi_info") or "",
            wifi_password=settings.get("wifi_password") or "",
            ip_address=get_local_ip(),
            today_visitors=today_visitors,
            mode=self.guard.state.value,
            qr_path=str(self.qr_path),
            matched_item_name=str(matched.get("name", "")) if isinstance(matched, dict) else "",
            matched_item_price=str(matched.get("price", "")) if isinstance(matched, dict) else "",
            matched_item_image_path=str(matched.get("image_path", "")) if isinstance(matched, dict) else "",
            matched_item_status=str(matched.get("stock_status", "")) if isinstance(matched, dict) else "",
            matched_item_highlights=str(matched.get("highlights", "")) if isinstance(matched, dict) else "",
            anim_phase=int(now_mono * 2) % 4,
            presence_progress=self.guard.detector.progress(now_mono),
        )

    def _register_signals(self) -> None:
        def _on_signal(signum: int, _frame: Any) -> None:
            self._log(f"收到信号 {signum}，准备安全退出...")
            self.web_context.owner_relay.cancel(self._active_session_id)
            self._stop_event.set()
            self.supervisor.request_stop(reason=f"signal_{signum}")

        signal.signal(signal.SIGINT, _on_signal)
        signal.signal(signal.SIGTERM, _on_signal)
        atexit.register(self.busy_lock.release)

    def _start_web_server(self) -> None:
        if self.args.no_web:
            return
        self.web_server = create_web_server(
            context=self.web_context,
            host=self.args.host,
            port=self.args.port,
        )
        self.web_server.start_background()
        self._log(f"Web 管理台已启动: http://{get_local_ip()}:{self.web_server.bound_port}/")

    def _flash_light(self, times: int = 1, on_sec: float = 0.35, off_sec: float = 0.12) -> None:
        """线程安全地控制板载补光灯闪烁指定次数（唤醒闪 1 次，识别商品闪 2 次）。"""
        if not has_maix():
            return
        with self._light_lock:
            try:
                from maix.peripheral import light  # type: ignore

                led = light.Light()
                count = max(1, int(times))
                for idx in range(count):
                    led.on()
                    time.sleep(max(0.06, float(on_sec)))
                    led.off()
                    if idx < count - 1:
                        time.sleep(max(0.06, float(off_sec)))
            except Exception as exc:
                self._log(f"补光灯闪烁跳过: {exc}")

    def _flash_welcome_light(self, duration_sec: float = 0.35) -> None:
        """检测到顾客时控制板载补光灯亮一下，提示已唤醒开始接待。"""
        self._flash_light(times=1, on_sec=duration_sec)

    def _handle_catalog_matched(self, item: dict[str, Any]) -> None:
        """仅在摄像头视觉举物识别命中商品时异步闪灯两次；纯语音问价不闪灯。"""
        if not item.get("_from_vision"):
            return
        threading.Thread(
            target=self._flash_light,
            kwargs={"times": 2, "on_sec": 0.14, "off_sec": 0.12},
            name="item-matched-flash",
            daemon=True,
        ).start()

    def _ensure_welcome_wav(self, settings: dict[str, Any], text_override: str = "") -> Optional[Path]:
        """用面壁 VoxCPM2 将当前欢迎语（或指定短提示语）合成为本地缓存 WAV，避免每次唤醒重复请求。"""
        welcome = str(
            text_override
            or settings.get("welcome_msg")
            or settings.get("welcome_message")
            or "您好，有什么可以帮您的？可以让我查价格，咨询产品功能，或者把产品拿过来给我看。"
        ).strip()
        if not welcome:
            return None
        digest = hashlib.sha256(welcome.encode("utf-8")).hexdigest()[:12]
        cache_path = self.data_dir / f"welcome_{digest}.wav"
        if cache_path.is_file() and cache_path.stat().st_size > 44:
            return cache_path

        api_key = str(settings.get("ocr_api_key") or os.environ.get("MODELBEST_API_KEY") or "").strip()
        base_url = str(settings.get("ocr_base_url") or os.environ.get("MODELBEST_BASE_URL") or "").strip() or None
        if not api_key:
            return None
        res = ocr_importer.synthesize_speech_wav(
            text=welcome,
            api_key=api_key,
            base_url=base_url,
        )
        if not res.get("ok") or not res.get("audio_bytes"):
            self._log(f"欢迎语 VoxCPM2 预合成跳过: {res.get('error')}")
            return None
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_suffix(".wav.tmp")
            tmp.write_bytes(res["audio_bytes"])
            os.replace(tmp, cache_path)
            self._log(f"已缓存 VoxCPM2 迎宾语音: {cache_path.name} ({len(res['audio_bytes'])} bytes)")
            return cache_path
        except OSError as exc:
            self._log(f"保存迎宾语音缓存失败: {exc}")
            return None

    def _play_wake_chime(self) -> None:
        """为「你好松果」语音唤醒播放 0.28s 柔和清脆双音提示音（纯标准库生成），避免长迎宾语导致首句落入 O5 建会话盲区。"""
        aplay_bin = shutil.which("aplay")
        if not aplay_bin:
            return
        chime_path = self.data_dir / "wake_chime_v1.wav"
        if not chime_path.is_file() or chime_path.stat().st_size <= 44:
            try:
                import math
                import struct
                import wave

                sr = 16000
                frames = bytearray()
                # 两个柔和正弦渐弱音符：E5(659Hz, 120ms) -> A5(880Hz, 160ms)
                for freq, dur_ms in ((659.25, 120), (880.0, 160)):
                    n = int(sr * dur_ms / 1000.0)
                    for i in range(n):
                        t = i / sr
                        env = min(1.0, i / 120.0) * math.exp(-t * 14.0)
                        val = int(11000 * env * math.sin(2.0 * math.pi * freq * t))
                        frames.extend(struct.pack("<h", max(-32767, min(32767, val))))
                chime_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = chime_path.with_suffix(".wav.tmp")
                with wave.open(str(tmp), "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(sr)
                    wf.writeframes(bytes(frames))
                os.replace(tmp, chime_path)
            except Exception as exc:
                self._log(f"生成唤醒提示音失败: {exc}")
                return
        for args in ([aplay_bin, "-q", "-D", "plughw:0,1", str(chime_path)], [aplay_bin, "-q", str(chime_path)]):
            try:
                proc = subprocess.run(args, capture_output=True, timeout=5)
                if proc.returncode == 0:
                    time.sleep(0.05)
                    return
            except Exception:
                continue

    def _play_welcome_greeting(self, settings: dict[str, Any], text_override: str = "") -> None:
        """在启动 O5 前通过 plughw:0,1 同步播报迎宾语，播完自动释放声卡供 O5 独占使用。"""
        aplay_bin = shutil.which("aplay")
        if not aplay_bin:
            return
        wav_path = self._ensure_welcome_wav(settings, text_override=text_override)
        if wav_path is None or not wav_path.is_file():
            return
        # MaixCAM2 无默认 ALSA 设备，必须优先指定 plughw:0,1，且同步播完并留出声卡释放缓冲再交接给 O5
        t0 = time.monotonic()
        for args in ([aplay_bin, "-q", "-D", "plughw:0,1", str(wav_path)], [aplay_bin, "-q", str(wav_path)]):
            try:
                proc = subprocess.run(args, capture_output=True, timeout=15)
                if proc.returncode == 0:
                    elapsed_ms = (time.monotonic() - t0) * 1000.0
                    self.web_context.record_trace(
                        stage="welcome_tts",
                        model_name="VoxCPM2",
                        deployment="面壁 MAP API -> 本地 WAV 缓存（仅语音合成）",
                        tool_name="welcome_wav_play",
                        input_summary=f"迎宾缓存 {wav_path.name}",
                        decision_summary="本地播放迎宾语音并释放声卡（仅播报，不参与对话与商品决策）",
                        guardrail_flag="aux_tts_channel",
                        latency_ms=elapsed_ms,
                    )
                    time.sleep(0.05)
                    return
            except Exception:
                continue

    def _trace_session(self, step: str) -> None:
        """将唤醒交接关键步骤同步 fsync 到持久化日志，避免硬件异常重启丢失现场。"""
        try:
            trace_path = self.data_dir / "session_trace.log"
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            with trace_path.open("a", encoding="utf-8") as fh:
                fh.write(f"[{ts}] {step}\n")
                fh.flush()
                os.fsync(fh.fileno())
        except Exception:
            pass

    def _run_o5_session(
        self,
        trigger_type: str,
        settings: dict[str, Any],
        *,
        welcome_override: str = "",
        pending_shop_action: Optional[str] = None,
    ) -> None:
        # 移交声卡给 VoxCPM2 / o5-harness-rs 前，同步暂停待机语音唤醒释放 ALSA 麦克风
        if hasattr(self, "_voice_wake"):
            self._voice_wake.pause()
        # 新会话开始前确保硬件麦克风处于正常收音态，并清空上一轮商品核对卡
        self._set_mic_mute(False)
        self.web_context.set_pending_shop_action(pending_shop_action)
        self._trace_session(f"session_begin trigger={trigger_type}")
        self.web_context.set_last_matched_item(None)
        self._last_active_matched_key = ""
        self._ui.show(self._disp, self._build_view_state(settings))
        # 先提前释放待机摄像头，再与迎宾语并行闪灯，缩短迎宾结束到 O5 建会话的等待盲区
        self._release_camera_for_o5()
        self._trace_session("flash_start")
        threading.Thread(
            target=self._flash_welcome_light,
            args=(0.35,),
            name="welcome-flash",
            daemon=True,
        ).start()
        self._trace_session("welcome_start")
        # 统一用 0.28s 清脆响应提示音并立刻拉起 O5，由 O5 就绪后按统一音量只问候 1 次，
        # 彻底消除“先满音量静态播报迎宾语 -> 建会话盲区首句丢失 -> O5 再小声重复问候”的双重播报问题。
        if not welcome_override:
            self._play_wake_chime()
        else:
            self._play_welcome_greeting(settings, text_override=welcome_override)
        self._trace_session("welcome_done")
        try:
            sess = self.storage.create_session(trigger_type=trigger_type)
            self._active_session_id = int(sess["id"])
        except Exception as exc:
            self._log(f"创建会话记录失败: {exc}")
            self._active_session_id = None

        self._last_active_tick_ui = 0.0
        self._last_active_matched_key = ""
        # 触屏点击「开始营业 / 闭店打烊」时，临时切换为专属口令核验 O5 配置，退出会话无条件还原
        swapped_passphrase_cfg = False
        if pending_shop_action in ("open_shop", "close_shop"):
            try:
                existing = o5_config_gen._load_json_dict(self.o5_config_path)
                pass_cfg = o5_config_gen.build_passphrase_o5_config(
                    action=pending_shop_action,
                    settings=settings,
                    existing_config=existing,
                )
                o5_config_gen.atomic_write_json(self.o5_config_path, pass_cfg)
                swapped_passphrase_cfg = True
                self._log(f"已临时切换 O5 为专属口令核验模式: action={pending_shop_action}")
            except Exception as exc:
                self._log(f"切换口令核验 O5 配置失败: {exc}")

        self.guard.mark_active()
        self._trace_session("o5_launch")
        try:
            result = self.supervisor.run_session(trigger_type=trigger_type)
        finally:
            if swapped_passphrase_cfg:
                try:
                    latest_settings = _read_settings(self.storage)
                    o5_config_gen.safe_sync(
                        active=False,
                        settings=latest_settings,
                        storage=self.storage,
                        target_path=self.o5_config_path,
                    )
                    self._log("已还原完整门店导购 O5 配置。")
                except Exception as exc:
                    self._log(f"还原门店导购 O5 配置失败: {exc}")
        self._trace_session(f"o5_exit reason={result.end_reason} code={result.exit_code}")
        self.guard.begin_handoff_standby()
        # 给 O5 子进程（含 feeder_camera.py）与 AX630C VI/IVPS 内核驱动留足回收时间，防重开摄像头报 0x800d0115
        time.sleep(1.2 if result.needs_error_recover else 0.6)

        if result.needs_error_recover:
            self.guard.enter_error_recover(reason=result.error_message or result.end_reason)
            self._ui.show(self._disp, self._build_view_state(settings))
        else:
            # 会话结束后要求镜头前人员离开再进入才二次触发 vision_auto，防止静坐办公时反复循环唤醒
            self.guard.complete_standby(enter_cooldown=True, require_leave=True)
        # 退出 O5 回待机后恢复「你好松果」语音唤醒监听
        if hasattr(self, "_voice_wake") and self._voice_wake_enabled:
            self._voice_wake.resume()

    def run(self) -> int:
        """启动 DeskGreeter 主循环。"""
        self._register_signals()

        ok, lock_detail = self.busy_lock.acquire()
        if not ok:
            self._log(f"无法获取 OTA 防打断锁 ({self.busy_lock.path}): {lock_detail}")
            if not self.args.dry_run:
                return 2
            self._log("dry-run 模式忽略 busy 锁写入失败，继续执行。")

        try:
            self._start_web_server()
            self.guard.mark_ready()

            if self.args.dry_run:
                settings = _read_settings(self.storage)
                self._log(f"dry-run 模式自检通过: db={self.db_path}, o5_config={self.o5_config_path}")
                self._log(f"当前状态快照: {self.guard.snapshot()}")
                self._handle_config_sync(settings)
                return 0

            if not has_maix():
                self._log(
                    "未检测到 MaixPy 硬件环境（缺少 maix 包）。"
                    "电脑端联调请运行 run_local.py，或使用 --dry-run 做无硬件自检。"
                )
                return 1

            # 从桌面图标启动时脱离 launcher.service cgroup，防止 o5-harness-rs 清理 launcher 时连带杀掉主进程
            self._escaped_launcher = _escape_launcher_supervision()
            if self._escaped_launcher:
                self._log("已脱离 launcher.service cgroup，退出时将自动恢复桌面。")

            settings = _read_settings(self.storage)
            try:
                self._handle_config_sync(settings)
            except Exception as exc:
                self._log(f"警告: 启动同步 o5_config.json 失败: {exc}")

            threading.Thread(
                target=self._ensure_welcome_wav,
                args=(dict(settings),),
                name="welcome-tts-prewarm",
                daemon=True,
            ).start()
            last_ui_refresh = 0.0
            last_settings_refresh = time.monotonic()
            was_pressed = False
            cam_fail_count = 0
            max_cam_failures = 5
            retry_after = 0.0

            def vision_failed(stage: str, exc: Exception, now: float) -> None:
                nonlocal cam_fail_count, retry_after
                cam_fail_count += 1
                self.guard.detector.reset()
                self._log(f"{stage}失败 ({cam_fail_count}/{max_cam_failures}): {exc}")
                retry_after = now + 0.5
                if cam_fail_count >= max_cam_failures:
                    self._detector = None
                    self.guard.enter_error_recover(reason=f"{stage}:{exc}", now=now)
                    retry_after = max(retry_after, self.guard.error_until)
                    cam_fail_count = 0

            self._log("进入板端守门待机主循环。")
            self._voice_wake.start()

            while not self._stop_event.is_set():
                now = time.monotonic()
                self.guard.tick(now)
                # 降频至每 1.0s 读取一次 SQLite 设置，避免 20Hz 空转查库
                if now - last_settings_refresh >= 1.0:
                    settings = _read_settings(self.storage)
                    self._refresh_thresholds_from_settings(settings)
                    last_settings_refresh = now

                # 首次启动和重开共用恢复逻辑。等待重试时仍处理触摸与屏幕刷新。
                if self._cam is None and now >= retry_after:
                    try:
                        self._open_hardware()
                    except Exception as exc:
                        vision_failed("打开摄像头", exc, now)

                # 读取触屏事件（加异常保护与按下边沿检测防长按连发）
                if self._ts is not None:
                    try:
                        tx, ty, pressed = self._ts.read()
                    except Exception as exc:
                        self._log(f"读取触屏异常: {exc}")
                        tx, ty, pressed = 0, 0, False
                    if pressed and not was_pressed:
                        action = hit_test(tx, ty)
                        if action == "exit":
                            self._log("用户点击屏幕退出按钮。")
                            break
                        if action == "consult" and self.guard.request_manual_trigger("touch_button", now):
                            was_pressed = True
                            self._run_o5_session("touch_button", settings)
                            continue
                        if action == "shop_mode" and self.guard.state == GuardState.STANDBY:
                            was_pressed = True
                            if self._shop_exec_busy:
                                continue
                            settings = _read_settings(self.storage)
                            cur_status = str(settings.get("shop_status") or settings.get("status_label") or "")
                            is_closed = "打烊" in cur_status
                            target_action = "open_shop" if is_closed else "close_shop"
                            label = "营业模式" if target_action == "open_shop" else "闭店模式"
                            if self._shop_confirm_action == target_action and now < self._shop_confirm_until:
                                # 第二次点击确认：直接执行 Aqara 门店场景，不拉起 O5、不需口令
                                self._shop_confirm_action = ""
                                self._shop_confirm_until = 0.0
                                self._shop_exec_busy = True
                                self._shop_notice_text = f"正在执行{label}..."
                                self._shop_notice_until = time.monotonic() + 10.0
                                self._ui.show(self._disp, self._build_view_state(settings))
                                t0 = time.monotonic()
                                try:
                                    res = aqara_mcp.run_shop_scene(
                                        self.storage,
                                        target_action,
                                        config_path=self.data_dir / "aqara_mcp.json",
                                        source="touch_confirmed",
                                    )
                                    self.web_context.record_trace(
                                        stage="touch_shop_mode",
                                        model_name="Aqara-MCP",
                                        deployment="松果触屏二次确认 -> Aqara MCP",
                                        tool_name="run_shop_scene",
                                        input_summary=f"action={target_action}",
                                        decision_summary=str(res.get("say") or "")[:200],
                                        guardrail_flag="ok" if res.get("ok") else str(res.get("scene_status") or "error"),
                                        latency_ms=(time.monotonic() - t0) * 1000.0,
                                    )
                                    self._log(f"触屏二次确认执行 {target_action}: ok={res.get('ok')} status={res.get('scene_status')}")
                                    self._shop_notice_text = (
                                        f"已切换为{'营业中' if target_action == 'open_shop' else '已打烊'}"
                                        if res.get("ok")
                                        else str(res.get("say") or f"{label}执行失败")[:40]
                                    )
                                    self._shop_notice_until = time.monotonic() + 5.0
                                    if res.get("ok"):
                                        spoken = (
                                            "早上好，新的一天，加油"
                                            if target_action == "open_shop"
                                            else "已执行闭店场景，今天辛苦了"
                                        )
                                        def _speak_shop_mode(cfg_snap: dict[str, Any], text_to_say: str) -> None:
                                            self._voice_wake.pause()
                                            try:
                                                self._play_welcome_greeting(cfg_snap, text_to_say)
                                            finally:
                                                if self._voice_wake_enabled and self.guard.state == GuardState.STANDBY:
                                                    self._voice_wake.resume()

                                        threading.Thread(
                                            target=_speak_shop_mode,
                                            args=(dict(settings), spoken),
                                            name="shop-mode-tts",
                                            daemon=True,
                                        ).start()
                                finally:
                                    self._shop_exec_busy = False
                                settings = _read_settings(self.storage)
                                self._ui.show(self._disp, self._build_view_state(settings))
                                last_ui_refresh = time.monotonic()
                            else:
                                # 第一次点击：进入 8 秒二次确认态
                                self._shop_confirm_action = target_action
                                self._shop_confirm_until = now + 8.0
                                self._shop_notice_text = f"请在 8 秒内再次点击右侧按钮确认{label}"
                                self._shop_notice_until = now + 8.0
                                self._log(f"触屏首次点击营业/打烊按钮，等待 8s 二次确认: target={target_action}")
                                self._ui.show(self._disp, self._build_view_state(settings))
                                last_ui_refresh = now
                            continue
                    was_pressed = bool(pressed)

                # 定时刷新待机迎宾屏（检测走近停留时提频至 4Hz，无人时回落 1Hz 省电）
                ui_interval = 0.25 if self.guard.detector.is_tracking else 1.0
                if now - last_ui_refresh >= ui_interval:
                    self._ui.show(self._disp, self._build_view_state(settings))
                    last_ui_refresh = now

                # 待机「你好松果」语音唤醒轮询（与近距人形、触屏三路并存）
                if self._voice_wake_enabled and self.guard.state == GuardState.STANDBY:
                    wake_hit = self._voice_wake.poll_triggered()
                    if wake_hit is not None and self.guard.request_manual_trigger("voice_wake", now):
                        self._log(
                            f"语音唤醒触发 O5: phrase={wake_hit.get('phrase')} backend={wake_hit.get('backend')}"
                        )
                        self.web_context.record_trace(
                            stage="standby_guard",
                            model_name=str(wake_hit.get("backend") or "voice_wake"),
                            deployment="松果 CAM 待机语音唤醒 -> o5-harness-rs",
                            tool_name="voice_wake_trigger",
                            input_summary=f"phrase={wake_hit.get('phrase')}",
                            decision_summary="命中固定唤醒词「你好松果」，释放麦克风并进入实时音视频交互",
                            guardrail_flag="aux_standby_guard",
                        )
                        self._run_o5_session("voice_wake", settings)
                        continue

                # 近距人形检测（受 auto_wake_enabled 开关控制）
                if (
                    self._auto_wake_enabled
                    and self._cam is not None
                    and self._detector is not None
                    and self.guard.state == GuardState.STANDBY
                ):
                    stage = "读取摄像头帧"
                    try:
                        img = self._cam.read()
                        if img is None:
                            # 等待驱动首帧时允许短暂空帧，避免重开后永远等不到第二帧。
                            if cam_fail_count + 1 < max_cam_failures:
                                cam_fail_count += 1
                                self.guard.detector.reset()
                                time.sleep(0.1)
                                continue
                            raise OSError("摄像头返回空帧")
                        stage = "检测人形"
                        objs = self._detector.detect(img, conf_th=0.5, iou_th=0.45)
                        ratios = [compute_box_ratio(obj.w, obj.h, img.width(), img.height())
                                  for obj in objs if getattr(obj, "class_id", -1) == 0]
                    except Exception as exc:
                        self._release_camera_for_o5()
                        vision_failed(stage, exc, now)
                        continue
                    cam_fail_count = 0
                    trigger = self.guard.process_detection(ratios, now)
                    if trigger is not None:
                        self._log(f"检测到近距访客停留，触发 O5: {trigger}")
                        max_ratio = round(max(ratios), 3) if ratios else 0.0
                        self.web_context.record_trace(
                            stage="standby_guard",
                            model_name="YOLO11n",
                            deployment="松果 CAM 端侧 NPU（仅待机守门）",
                            tool_name="person_trigger",
                            input_summary=f"trigger={trigger}, max_box_ratio={max_ratio}",
                            decision_summary="近距停留达标，移交摄像头与声卡启动 MiniCPM-o-5.0（不参与业务决策）",
                            guardrail_flag="aux_standby_guard",
                        )
                        self._run_o5_session(trigger, settings)
                        continue
                elif not self._auto_wake_enabled:
                    self.guard.detector.reset()

                time.sleep(0.05)

            return 0
        finally:
            if hasattr(self, "_voice_wake"):
                self._voice_wake.stop()
            self._set_mic_mute(False)
            self._close_hardware()
            if self.web_server is not None:
                try:
                    self.web_server.shutdown()
                except Exception:
                    pass
            try:
                self.storage.close()
            except Exception:
                pass
            self.busy_lock.release()
            if self._escaped_launcher:
                time.sleep(0.4)
                _restore_launcher_service()
            self._log("DeskGreeter 已安全退出。")


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="DeskGreeter 板端守门主程序")
    parser.add_argument("--data-dir", default="data", help="本地数据目录（默认 data）")
    parser.add_argument("--host", default=DEFAULT_HOST, help="Web 管理台监听地址（默认 0.0.0.0）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Web 管理台监听端口（默认 8088）")
    parser.add_argument("--no-web", action="store_true", help="不启动内嵌 Web 管理台")
    parser.add_argument("--busy-lock", default=DEFAULT_BUSY_LOCK_PATH, help="OTA 防打断锁文件路径")
    parser.add_argument("--o5-bin", default=DEFAULT_O5_BINARY, help="o5-harness-rs 可执行文件路径")
    parser.add_argument("--o5-log", default=DEFAULT_O5_LOG_PATH, help="o5_harness_rs.log 日志文件路径")
    parser.add_argument("--o5-config", default="", help="o5_config.json 输出路径（默认按官方路径）")
    parser.add_argument("--detector-model", default=DEFAULT_DETECTOR_MODEL, help="人形检测模型路径")
    parser.add_argument("--dry-run", action="store_true", help="无硬件自检模式（验证 DB/配置/Web 启动后退出）")
    # 兼容 MaixCAM2 桌面启动器附加的空字符串或系统参数
    args, _ = parser.parse_known_args(argv)
    return args


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    app = DeskGreeterApp(args)
    return app.run()


if __name__ == "__main__":
    sys.exit(main())
