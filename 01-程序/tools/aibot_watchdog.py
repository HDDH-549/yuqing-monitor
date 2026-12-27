# -*- coding: utf-8 -*-
"""企微机器人看门狗：每 60 秒确认长连接服务在跑，不在就拉起来。

为什么要它：本机 `schtasks.exe` 被安全策略拉黑，做不了分钟级计划任务；
定时任务最快只能到小时级。看门狗把「挂掉→恢复」从最多 1 小时压到 1 分钟。

层级（从快到慢）：
  1. src\\aibot_server.py 内部断线重连（2/5/10/30/60s）
  2. 本看门狗，60s 一次（进程被 kill / 崩溃 / 卡死）
  3. 开机自启 vbs + 每小时定时任务「企微机器人保活」兜底（看门狗本身也被杀了/重启后）

用法：
  python tools\\aibot_watchdog.py            # 常驻
  python tools\\aibot_watchdog.py --status   # 只看状态
"""
import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
TOOLS = ROOT / "tools"
DATA = ROOT / "data"
LOGS = ROOT / "logs"
WD_LOCK = DATA / ".aibot_watchdog.pid"
WD_LOG = LOGS / "aibot_watchdog.log"

for p in (str(SRC), str(TOOLS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import aibot_keepalive as K   # noqa: E402

log = logging.getLogger("aibot.wd")
INTERVAL = 60


def setup_log():
    LOGS.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%m-%d %H:%M:%S")
    fh = logging.FileHandler(WD_LOG, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    log.setLevel(logging.INFO)


def read_wd() -> int:
    if not WD_LOCK.exists():
        return 0
    try:
        pid = int(json.loads(WD_LOCK.read_text(encoding="utf-8")).get("pid") or 0)
    except Exception:
        return 0
    return pid if K._alive(pid) else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()

    if args.status:
        wd = read_wd()
        bot = K.status() or {}
        print(f"watchdog: {'running pid=%d' % wd if wd else 'not running'} | "
              f"bot: {'running pid=%d' % bot['pid'] if bot else 'not running'}")
        return

    cur = read_wd()
    if cur and cur != os.getpid():
        print(f"watchdog already running pid={cur}")
        return

    setup_log()
    WD_LOCK.write_text(json.dumps({"pid": os.getpid(), "ts": time.time()}), encoding="utf-8")
    log.info("看门狗启动 pid=%d，每 %ds 巡检一次", os.getpid(), INTERVAL)
    started = 0
    try:
        while True:
            try:
                if not K.status():
                    pid = K.start_detached()
                    started += 1
                    log.warning("发现机器人未运行 → 已拉起 pid=%s（累计拉起 %d 次）", pid, started)
                    time.sleep(5)
                    if K.status():
                        log.info("确认已起来")
                    else:
                        log.error("拉起后 5 秒仍未写锁，见 logs\\aibot.log")
            except Exception as e:
                log.warning("巡检异常：%s: %s", type(e).__name__, e)
            time.sleep(INTERVAL)
    except KeyboardInterrupt:
        log.info("看门狗退出")
    finally:
        try:
            if WD_LOCK.exists():
                WD_LOCK.unlink()
        except Exception:
            pass


if __name__ == "__main__":
    main()
