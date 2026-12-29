"""故障注入只使用合成画面与临时路径，不访问松果板。"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import main
from greeter import supervisor


class RecoveryTests(unittest.TestCase):
    def exercise(self, fault):
        with tempfile.TemporaryDirectory() as tmp:
            args = main.parse_args(["--data-dir", tmp, "--busy-lock", tmp + "/lock",
                                    "--o5-config", tmp + "/config", "--no-web"])
            app = main.DeskGreeterApp(args)
            app._register_signals = Mock()
            app._ensure_welcome_wav = Mock()
            app._ui = Mock()
            app._log = Mock()
            app.guard.enter_error_recover = Mock(wraps=app.guard.enter_error_recover)
            clock = [5.0]
            attempts = []
            frame = SimpleNamespace(width=lambda: 640, height=lambda: 480)

            def tick(delay):
                clock[0] += max(delay, 0.5)
                if clock[0] > 60:
                    app._stop_event.set()

            def fail(stage):
                if stage != fault or len(attempts) >= 5:
                    return
                attempts.append(stage)
                raise RuntimeError(stage)

            def read():
                fail("read")
                if fault in ("empty", "warmup") and len(attempts) < (5 if fault == "empty" else 2):
                    attempts.append(fault)
                    return None
                return frame

            def detect(*args, **kwargs):
                fail("detect")
                attempts.append("recovered")
                app._stop_event.set()
                return []

            def open_devices():
                fail("open")
                app._cam = SimpleNamespace(read=read)
                app._detector = SimpleNamespace(detect=detect)

            app._open_hardware = Mock(side_effect=open_devices)
            with patch.object(main, "has_maix", return_value=True), \
                    patch.object(main, "_escape_launcher_supervision", return_value=False), \
                    patch.object(main, "get_local_ip", return_value="offline"), \
                    patch.object(main, "release_camera"), \
                    patch.object(main.time, "sleep", side_effect=tick), \
                    patch.object(main.time, "monotonic", side_effect=lambda: clock[0]):
                self.assertEqual(app.run(), 0)
            self.assertEqual(attempts[-1], "recovered")
            self.assertEqual(app.guard.enter_error_recover.call_count, 0 if fault == "warmup" else 1)
            if fault == "warmup":
                self.assertEqual(app._open_hardware.call_count, 1)
            self.assertFalse(Path(args.busy_lock).exists())

    def test_open_read_empty_and_inference_then_recover(self):
        for phase in ("open", "read", "empty", "detect", "warmup"):
            with self.subTest(phase=phase):
                self.exercise(phase)

    def test_normal_and_abnormal_child_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            for code in (0, 7):
                child = Mock()
                child.poll.return_value = child.wait.return_value = code
                config = supervisor.O5SupervisorConfig(log_path=tmp + "/o5",
                                                        camera_release_wait=0, post_exit_wait=0)
                sup = supervisor.O5Supervisor(config, subprocess_factory=lambda *_: child,
                                              cleanup_stale_cb=lambda *_: 0, log_fn=lambda *_: None)
                self.assertEqual(sup.run_session().needs_error_recover, bool(code))
