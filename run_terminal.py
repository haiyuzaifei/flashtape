"""本地 FlashTape 新闻驱动打板终端一键启动脚本。

用法：
    PYTHONPATH=. .venv/bin/python run_terminal.py --port 8787
"""

from __future__ import annotations

import argparse

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description="启动本地自托管 FlashTape /trade 新闻打板终端")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机 127.0.0.1，更安全）")
    parser.add_argument("--port", type=int, default=8787, help="监听端口（默认 8787）")
    parser.add_argument("--reload", action="store_true", help="开发热重载模式")
    args = parser.parse_args()

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        try:
            from src.terminal.execution_engine import SettingsStore

            if not SettingsStore().effective_password():
                print(
                    "[SECURITY WARNING] 正在监听非本机网卡 (%s) 且未配置访问密码！"
                    "建议立即通过环境变量 FLASHTAPE_AUTH_PASSWORD（或 TERMINAL_PASSWORD）或 Web 设置页开启密码锁，或仅监听 127.0.0.1。"
                    % args.host
                )
        except Exception:
            pass

    print(f"[FlashTape] 本地新闻打板终端启动中 -> http://{args.host}:{args.port}/trade")
    uvicorn.run(
        "src.terminal.app:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level="info",
    )


if __name__ == "__main__":
    main()
