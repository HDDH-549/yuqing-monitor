# -*- coding: utf-8 -*-
"""启动后的自检判定：机器人到底有没有活下来？

  python tools\\aibot_selfcheck.py

退出码 0=活着，9=没活下来。给 启动企微机器人.bat 用，也可单独跑。
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "data" / ".aibot_running"
WD_LOCK = ROOT / "data" / ".aibot_watchdog.pid"


def _alive(pid: int) -> bool:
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
                return False
            return code.value == 259
        finally:
            k32.CloseHandle(h)
    except Exception:
        return False


def _pid_of(p: Path) -> int:
    if not p.exists():
        return 0
    try:
        return int(json.loads(p.read_text(encoding="utf-8")).get("pid") or 0)
    except Exception:
        return 0


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    bot_pid = _pid_of(LOCK)
    wd_pid = _pid_of(WD_LOCK)
    bot_ok = _alive(bot_pid)
    wd_ok = _alive(wd_pid)

    print("  ==========================================")
    if bot_ok:
        print(f"   机器人：✅ 运行中  pid={bot_pid}")
    else:
        print(f"   机器人：❌ 没在跑" + (f"（锁里 pid={bot_pid} 但进程已死）" if bot_pid else "（无锁文件）"))
    print(f"   看门狗：{'✅ 运行中  pid=%d' % wd_pid if wd_ok else '❌ 没在跑'}")
    print("  ==========================================")

    if bot_ok:
        print()
        print("  现在可以去群里 @ 它试试了。")
    return 0 if bot_ok else 9


if __name__ == "__main__":
    sys.exit(main())
