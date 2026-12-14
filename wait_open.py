"""等待图文上传控制台端口就绪后自动打开浏览器（供「启动图文上传控制台.bat」调用）。

逻辑：每 1 秒探测一次 127.0.0.1:5410 是否可连接，最多等 60 秒；
一旦连通即调用系统默认浏览器打开控制台页面并退出。
这样能避免「服务还没起好浏览器就打开 → 显示拒绝连接」的问题。
"""
import socket
import sys
import time

try:
    import webbrowser
except Exception:  # pragma: no cover - 理论上不会缺失
    webbrowser = None

PORT = 5410
URL = f"http://127.0.0.1:{PORT}/"
TIMEOUT = 90  # 最多等待 90 秒（冷启动导入模块较慢，留足余量）


def main() -> int:
    for _ in range(TIMEOUT):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(1)
        try:
            if sock.connect_ex(("127.0.0.1", PORT)) == 0:
                if webbrowser is not None:
                    try:
                        webbrowser.open(URL)
                    except Exception:
                        pass
                return 0
        except OSError:
            pass
        finally:
            try:
                sock.close()
            except Exception:
                pass
        time.sleep(1)
    # 超时仍未就绪：不打开浏览器，交由主窗口展示启动日志
    return 1


if __name__ == "__main__":
    sys.exit(main())
