import os
import sys
import time
import socket
import subprocess
import webbrowser
import threading
from pathlib import Path
import uvicorn

PROJECT_ROOT = Path(__file__).parent.resolve()
sys.path.insert(0, str(PROJECT_ROOT))
os.environ["PYTHONPATH"] = str(PROJECT_ROOT)

PORT = 8000
HOST = "127.0.0.1"


def is_port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def free_port(port: int):
    current_pid = os.getpid()
    try:
        output = subprocess.check_output(f'netstat -ano | findstr ":{port} "', shell=True, text=True, errors="ignore")
        pids = set()
        for line in output.strip().splitlines():
            parts = line.split()
            if len(parts) >= 5 and "LISTENING" in line.upper():
                try:
                    pids.add(int(parts[-1]))
                except ValueError:
                    pass
        for pid in pids:
            if pid != current_pid and pid > 0:
                print(f"⚠️ 检测到端口 {port} 被旧进程 (PID: {pid}) 占用，正在自动释放...")
                subprocess.run(f"taskkill /F /PID {pid}", shell=True, capture_output=True)
                time.sleep(0.5)
    except Exception:
        pass


def open_browser_delayed(url: str, delay: float = 1.0):
    def _open():
        time.sleep(delay)
        try:
            webbrowser.open(url)
        except Exception:
            pass
    threading.Thread(target=_open, daemon=True).start()


if __name__ == "__main__":
    print("=" * 60)
    print("🚀 智写头条 · AI文章转写与质检工作台正在启动...")
    print(f"🌐 访问地址: http://{HOST}:{PORT}")
    print("=" * 60)

    if is_port_in_use(PORT, HOST):
        free_port(PORT)
        time.sleep(0.5)

    open_browser_delayed(f"http://{HOST}:{PORT}", delay=1.2)

    uvicorn.run("backend.app.main:app", host=HOST, port=PORT, reload=False)

