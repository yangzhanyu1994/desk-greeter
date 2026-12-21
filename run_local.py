#!/usr/bin/env python3
"""DeskGreeter 电脑端本地一键联调脚本。

用于在没有松果 CAM 硬件的 macOS/Linux/Windows 电脑上启动 8088 Web 管理台与
全部 5 个 O5 HTTP 工具端点，并模拟 supervisor 的 end_session 回调与配置同步状态。

示例用法：
    python3 run_local.py
    python3 run_local.py --host 127.0.0.1 --port 8088 --data-dir ./data
    python3 run_local.py --simulate-active
"""

from __future__ import annotations

import argparse
import re
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

from greeter import o5_config_gen, presets, storage
from greeter.notifier import Notifier
from greeter.web_server import WebAppContext, create_web_server


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="DeskGreeter 电脑端本地联调入口")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8088, help="监听端口（默认 8088）")
    parser.add_argument("--data-dir", default="data", help="本地数据目录（默认 ./data）")
    parser.add_argument(
        "--o5-config",
        default="",
        help="本地联调时可选的 o5_config.json 输出路径（留空则写入 <data-dir>/o5_config.local.json）",
    )
    parser.add_argument(
        "--simulate-active",
        action="store_true",
        help="模拟处于接待 ACTIVE 态，用于验证 safe_sync 延迟落盘逻辑",
    )
    parser.add_argument(
        "--https",
        action="store_true",
        help="启用本地自签 HTTPS（用于局域网手机浏览器解锁网页麦克风语音输入）",
    )
    return parser.parse_args()


def _is_proxy_or_link_local(ip: str) -> bool:
    """过滤回环、链路本地与代理 TUN 虚网卡（198.18.0.0/15）。"""
    return ip.startswith(("127.", "169.254.", "198.18.", "198.19."))


def _detect_lan_ips() -> List[str]:
    """探测本机真实局域网 IPv4 列表，避开代理虚网卡（198.18.x.x）。"""
    found: List[str] = []
    seen = set()

    def _add(ip: str) -> None:
        clean = ip.strip()
        if not clean or clean in seen or _is_proxy_or_link_local(clean):
            return
        seen.add(clean)
        found.append(clean)

    for cmd in (["ifconfig"], ["ip", "-4", "addr"]):
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
            if proc.returncode == 0:
                for m in re.finditer(r"\binet\s+(?:addr:)?(\d+\.\d+\.\d+\.\d+)\b", proc.stdout):
                    _add(m.group(1))
                if found:
                    break
        except (OSError, subprocess.SubprocessError):
            continue

    if not found:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                _add(str(s.getsockname()[0]))
        except OSError:
            pass

    def _priority(ip: str) -> int:
        if ip.startswith("192.168."):
            return 0
        if ip.startswith("10."):
            return 1
        if re.match(r"^172\.(1[6-9]|2\d|3[01])\.", ip):
            return 2
        return 3

    found.sort(key=_priority)
    return found or ["127.0.0.1"]


def _cert_covers_ips(cert_path: Path, ips: List[str]) -> bool:
    """检查已有自签证书的 SAN 是否覆盖当前所有局域网 IP。"""
    try:
        proc = subprocess.run(
            ["openssl", "x509", "-in", str(cert_path), "-noout", "-ext", "subjectAltName"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if proc.returncode != 0:
            return False
        text = proc.stdout
        return all(f"IP Address:{ip}" in text or f"IP:{ip}" in text for ip in ips)
    except (OSError, subprocess.SubprocessError):
        return False


def _ensure_self_signed_cert(data_dir: Path, lan_ips: List[str]) -> Tuple[Path, Path]:
    """在 data_dir 下生成或复用覆盖全部真实局域网 IP 的自签 HTTPS 证书。"""
    cert_path = data_dir / "local_dev_cert.pem"
    key_path = data_dir / "local_dev_key.pem"
    if cert_path.is_file() and key_path.is_file() and _cert_covers_ips(cert_path, lan_ips):
        return cert_path, key_path
    san_items = ["DNS:localhost", "IP:127.0.0.1"] + [f"IP:{ip}" for ip in lan_ips if ip != "127.0.0.1"]
    san = ",".join(san_items)
    cmd = [
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(key_path),
        "-out", str(cert_path),
        "-days", "365",
        "-subj", "/CN=DeskGreeter-Local",
        "-addext", f"subjectAltName={san}",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"生成自签证书失败（请确认已安装 openssl）：{proc.stderr.strip()}")
    return cert_path, key_path


def main() -> int:
    args = parse_args()
    data_dir = Path(args.data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "greeter.db"
    config_path = Path(args.o5_config).resolve() if args.o5_config else (data_dir / "o5_config.local.json")

    store = storage.GreeterStorage(str(db_path))
    notifier = Notifier()

    sim_state: Dict[str, Any] = {
        "active": bool(args.simulate_active),
        "pending_sync": False,
        "last_end_summary": "",
    }

    def config_sync_fn(settings: Dict[str, Any]) -> Dict[str, Any]:
        """联调态安全同步回调：调用 o5_config_gen.safe_sync 并打印状态。"""
        try:
            synced = o5_config_gen.safe_sync(
                active=sim_state["active"],
                settings=settings,
                target_path=str(config_path),
                storage=store,
            )
            if isinstance(synced, bool):
                sim_state["pending_sync"] = not synced
                status = "synced" if synced else "deferred"
            elif isinstance(synced, dict):
                pending = bool(synced.get("pending_sync", synced.get("pending", False)))
                status = str(synced.get("status") or ("deferred" if pending else "synced"))
                sim_state["pending_sync"] = pending
            else:
                status = "synced"
                sim_state["pending_sync"] = False
        except Exception as exc:
            print(f"[run_local] safe_sync 调用异常：{exc}")
            status = "error"
        print(f"[run_local] safe_sync -> status={status}, active={sim_state['active']}, target={config_path}")
        return {"status": status, "pending": sim_state["pending_sync"]}

    def on_end_session(summary: str) -> None:
        """模拟 supervisor 收到 end_session 后 3 秒延迟退出 O5。"""
        sim_state["last_end_summary"] = summary
        print(f"[run_local] 收到 end_session 回调：summary={summary!r}，模拟 3 秒后切回待机")

        def _finish() -> None:
            time.sleep(3.0)
            sim_state["active"] = False
            print("[run_local] 模拟 O5 已平滑退出，状态切回 STANDBY")

        threading.Thread(target=_finish, daemon=True).start()

    ctx = WebAppContext(
        storage=store,
        notifier=notifier,
        presets_module=presets,
        config_sync_fn=config_sync_fn,
        on_end_session=on_end_session,
        is_active_fn=lambda: bool(sim_state["active"]),
        pending_sync_fn=lambda: bool(sim_state["pending_sync"]),
        data_dir=data_dir,
    )

    server = create_web_server(ctx, host=args.host, port=args.port)
    lan_ips = _detect_lan_ips()
    scheme = "http"
    if args.https:
        cert_path, key_path = _ensure_self_signed_cert(data_dir, lan_ips)
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
        server.httpd.socket = ssl_ctx.wrap_socket(
            server.httpd.socket,
            server_side=True,
            do_handshake_on_connect=False,
        )
        scheme = "https"
    print(f"[run_local] 数据库已初始化：{db_path}")
    print(f"[run_local] 管理台地址：{scheme}://{args.host}:{server.bound_port}/")
    if args.host == "0.0.0.0":
        print(f"[run_local] 手机访问地址：{scheme}://{lan_ips[0]}:{server.bound_port}/")
        if args.https:
            print("[run_local] 提示：地址栏请务必使用 https:// 开头（首次点「高级 -> 继续前往」）")
    print(f"[run_local] 模拟 ACTIVE 态：{sim_state['active']}")
    print("[run_local] 按 Ctrl+C 停止服务")

    def _stop(_sig: int, _frame: Any) -> None:
        print("\n[run_local] 正在关闭服务...")
        server.shutdown()
        sys.exit(0)

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
