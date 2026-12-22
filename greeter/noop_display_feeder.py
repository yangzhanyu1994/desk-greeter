#!/usr/bin/env python3
"""DeskGreeter 空显示喂流进程。

当 DeskGreeter 主程序独占 2.4" 屏幕展示商品核对卡与黑金 UI 时，
将 o5_config.json 的 device.displayFeederPath 指向本脚本，
持续安静消费 o5-harness-rs 经 stdin 推送的显示帧，避免官方 feeder_display.py
重复初始化 maix.display.Display() 争抢 AX630C VO 驱动并频繁崩溃重启。
"""
import signal
import sys

_running = True


def _stop(*_args) -> None:
    global _running
    _running = False


signal.signal(signal.SIGTERM, _stop)
signal.signal(signal.SIGINT, _stop)


def main() -> None:
    buf = sys.stdin.buffer
    while _running:
        try:
            chunk = buf.read(65536)
        except Exception:
            break
        if not chunk:
            break


if __name__ == "__main__":
    main()
