# -*- coding: utf-8 -*-
"""企微机器人保活：没在跑就拉起来（被定时任务每分钟/每 10 分钟调用）。

  python tools/aibot_keepalive.py            # 保活（静默，只在拉起时说话）
  python tools/aibot_keepalive.py --status   # 只看状态

为什么要单独一个脚本：企微「智能机器人长连接」**同一个机器人只允许一条连接**，
新连接会把旧连接踢掉，所以服务端必须有 pid 锁保证单实例（见 src/aibot_server.py）。
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
LOCK = ROOT / "data" / ".aibot_running"
LOG = ROOT / "logs" / "aibot.log"

if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _alive(pid: int) -> bool:
    """pid 是否真活着（OpenProcess 成功还不够：还要确认退出码仍是 STILL_ACTIVE）。"""
    if pid <= 0:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)
        if not h:
            return False
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return True
            return code.value == 259
        finally:
            k32.CloseHandle(h)
    except Exception:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


def status():
    if not LOCK.exists():
        return None
    try:
        info = json.loads(LOCK.read_text(encoding="utf-8"))
    except Exception:
        return None
    pid = int(info.get("pid") or 0)
    return info if _alive(pid) else None


def start_detached():
    """后台拉起（脱离父进程，不占当前会话）。"""
    LOG.parent.mkdir(parents=True, exist_ok=True)
    logf = open(LOG, "a", encoding="utf-8")
    flags = 0
    if os.name == "nt":
        DETACHED_PROCESS = 0x00000008
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        CREATE_NO_WINDOW = 0x08000000
        flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    p = subprocess.Popen(
        [sys.executable, str(SRC / "aibot_server.py")],
        cwd=str(ROOT), stdin=subprocess.DEVNULL,
        stdout=logf, stderr=subprocess.STDOUT,
        creationflags=flags, close_fds=True)
    return p.pid


# ── 看门狗（60s 粒度，弥补计划任务只有小时级）─────────────────
WD_LOCK = ROOT / "data" / ".aibot_watchdog.pid"


def watchdog_status():
    if not WD_LOCK.exists():
        return None
    try:
        info = json.loads(WD_LOCK.read_text(encoding="utf-8"))
    except Exception:
        return None
    return info if _alive(int(info.get("pid") or 0)) else None


def start_watchdog_detached():
    LOG.parent.mkdir(parents=True, exist_ok=True)
    logf = open(ROOT / "logs" / "aibot_watchdog.log", "a", encoding="utf-8")
    flags = 0
    if os.name == "nt":
        flags = 0x00000008 | 0x00000200 | 0x08000000
    p = subprocess.Popen(
        [sys.executable, str(ROOT / "tools" / "aibot_watchdog.py")],
        cwd=str(ROOT), stdin=subprocess.DEVNULL,
        stdout=logf, stderr=subprocess.STDOUT,
        creationflags=flags, close_fds=True)
    return p.pid


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--with-watchdog", action="store_true",
                    help="同时确保 60s 看门狗在跑（开机自启/定时任务用这个）")
    args = ap.parse_args()

    cur = status()
    if args.status:
        wd = watchdog_status() if WD_LOCK.exists() else None
        if cur:
            print(f"running pid={cur['pid']} since="
                  f"{time.strftime('%m-%d %H:%M', time.localtime(float(cur.get('ts') or 0)))}")
        else:
            print("not running")
        print(f"watchdog: {'running pid=%d' % wd['pid'] if wd else 'not running'}")
        return

    if cur:
        print(f"ok: running pid={cur['pid']}")
    else:
        pid = start_detached()
        time.sleep(3)
        cur = status()
        if cur:
            print(f"started: pid={cur['pid']}")
        else:
            print(f"started: pid={pid}（3 秒内未写锁，可能启动失败，查看 logs\\aibot.log）")

    if args.with_watchdog and not watchdog_status():
        wd = start_watchdog_detached()
        time.sleep(1)
        print(f"watchdog started: pid={wd}" if watchdog_status()
              else f"watchdog started: pid={wd}（未确认，见 logs\\aibot_watchdog.log）")


if __name__ == "__main__":
    main()
