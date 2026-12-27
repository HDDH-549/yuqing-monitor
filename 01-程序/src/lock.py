# -*- coding: utf-8 -*-
"""单浏览器（edge_profile）进程互斥 —— 抢占式。

规则书 §11.8：优先级 `xhs(5) > weibo(4) > douyin(3) > kuaishou(2) > stream(1)`。
2026-09-15 调整：星核科技拆为「主线(舆情系统/其它平台兜底) + 抖音/快手/微博 三条支线」，
故从原来三档扩为五档；strict 优先级避免同级互等（同级会互相 wait 到超时后双双开浏览器）。
  · 被抢占方（主线）：开跑前若有更高优先级在跑 → 本轮不启动；**每条取数前**再查一次，
    命中即优雅退出本轮（状态已落盘，不丢）。
  · 抢占方（支线/小红书）：先写自己的 flag（逼主线让位），再等其它线释放，拿到才开浏览器。
  · 僵尸 flag（pid 已死 / 超过 2 小时）自动失效。
"""
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

from paths import DATA_DIR, LOGS_DIR, ROOT

log = logging.getLogger(__name__)

PRIORITY = {"xhs": 5, "weibo": 4, "douyin": 3, "huixi": 2, "kuaishou": 2, "stream": 1}
FLAG_NAME = {"stream": ".stream_running", "douyin": ".douyin_running",
             "kuaishou": ".kuaishou_running", "weibo": ".weibo_running",
             "xhs": ".xhs_running",
             # 2026-10-30：启元线也要开浏览器（进链接截图），与主线同在 :00，必须互斥
             "huixi": ".huixi_running",
             # 2026-10-27 补：微信线也有自己的锁（run_wechat 的 wx_lock 写同名文件），
             # 注册进来后 running('wx') / spawn_resume('wx') / wait_others_clear 才认它。
             "wx": ".wx_running",
             # 2026-10-27 新增：主动线（企微机器人 @ 贴链接按需跑一次）。
             # 用户口径：「碰到定时线时，以主动线为先，跑完再接着跑定时线」。
             # 注意：它**不进 PRIORITY** —— 目的是让定时线在启动时"等"，而不是被中途抢占退出
             #      （浏览器同一时刻只能一个进程，中途抢占无意义且会丢已采数据）。
             "ondemand": ".ondemand_running"}
STALE_SECONDS = 2 * 3600
# 2026-10-27：主动线单次最长 7 分钟（on_demand 的 subprocess timeout=420s），
# 却沿用 2 小时的过期阈值 → 一旦进程崩了残留标记，**所有定时线会在整整 2 小时里
# 每条边界都「让位」退出**（实测 14:57、17:19 各撞了一次，微信线只跑完 1 个关键词就停）。
# 所以按线单独设过期时间：主动线 15 分钟，其它沿用 2 小时。
STALE_OVERRIDE = {"ondemand": 15 * 60}


def ondemand_begin() -> bool:
    """标记「主动线在跑」。已在跑（同名活进程）返回 False。"""
    return claim("ondemand")


def ondemand_end():
    release("ondemand")


def ondemand_running() -> bool:
    return running("ondemand")


def wait_ondemand(timeout: float = 1800.0, poll: float = 5.0, tag: str = "") -> bool:
    """定时线用：**等主动线跑完**（不是跳过本轮）。

    返回 True = 可以继续跑；False = 等超时（调用方自行决定是否照常跑）。
    """
    t0 = time.time()
    first = True
    while time.time() - t0 < timeout:
        info = read("ondemand")
        if not info:
            if not first:
                log.info("  主动线已结束（共等 %.0f 秒）→ 定时线接着跑", time.time() - t0)
            return True
        if first:
            _m = timeout / 60.0
            log.info("  主动线正在跑（pid=%s）→ 定时线等待，跑完再接着跑（最多等 %s）",
                     info.get("pid"), (f"{_m:.0f} 分钟" if _m >= 1 else f"{timeout:.0f} 秒"))
            first = False
        time.sleep(poll)
    left = read("ondemand")
    if left:
        log.warning("  主动线等了 %.0f 分钟仍未结束 → 本轮照常跑（可能撞锁被跳过）", timeout / 60.0)
        return False
    return True


def _flag_path(name: str) -> Path:
    return DATA_DIR / FLAG_NAME[name]


# ── 让位 / 续跑（2026-10-27 用户口径：主动线为先，跑完再接着跑定时线）──────────
# 定时线跑到一半遇到主动线 → 在**条目边界**让位退出（已处理状态早已落盘，不丢），
# 并把本轮启动参数写进 data/.resume_<line>.json；主动线收尾时调 spawn_resume 原样拉起。
RESUME_SCRIPT = {"xhs": "src/run_xhs.py", "stream": "src/run_stream.py",
                 "douyin": "src/run_stream.py", "weibo": "src/run_stream.py",
                 "kuaishou": "src/run_stream.py", "wx": "src/run_wechat.py"}


def _resume_path(line: str) -> Path:
    return DATA_DIR / f".resume_{line}.json"


def request_resume(line: str, argv: List[str], done: int = 0) -> None:
    """让位时登记「稍后接着跑」：记下本轮的启动参数。"""
    try:
        _resume_path(line).write_text(
            json.dumps({"line": line, "argv": [str(a) for a in argv],
                        "done": done, "ts": time.time()}, ensure_ascii=False),
            encoding="utf-8")
    except Exception as e:
        log.warning("  登记续跑失败: %s", str(e)[:80])


def peek_resume(line: str) -> Optional[Dict]:
    """读续跑登记（不删除）。"""
    p = _resume_path(line)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def take_resume(line: str) -> Optional[Dict]:
    """取走续跑登记（取走即删，避免重复拉起）。"""
    info = peek_resume(line)
    if info is not None:
        try:
            _resume_path(line).unlink()
        except Exception:
            pass
    return info


def spawn_resume(line: str, wait_lock: float = 60.0, poll: float = 3.0) -> bool:
    """主动线收尾后，把让位的定时线**立刻**原样拉起来续跑（脱离当前进程，日志独立成文件）。

    2026-10-27 修两个会丢续跑的缺陷：
      ① **竞态**：被抢占的定时线要走完 `finally`（存盘、释放锁）才真正退出，
         主动线收尾的瞬间它往往**还占着锁** → 旧代码直接 `return False`，
         续跑登记就烂在 `.resume_<line>.json` 里没人管，要等下一个整点才跑。
         现在改成**等锁释放**（最多 wait_lock 秒）再拉起。
      ② 旧代码先 `take_resume`（取走即删）再校验 script/argv → 校验失败时登记已被吃掉。
         现在先 `peek` 校验，确认要拉起时才 `take`。
    """
    info = peek_resume(line)
    if not info:
        return False
    script = RESUME_SCRIPT.get(line)
    argv = [str(a) for a in (info.get("argv") or [])]
    if not script or not argv:
        log.warning("  %s 续跑登记无效（script/argv 缺失）→ 丢弃", line)
        take_resume(line)
        return False

    # ① 先等被抢占的定时线把锁释放掉
    t0 = time.time()
    while running(line) and time.time() - t0 < wait_lock:
        time.sleep(poll)
    if running(line):
        log.info("  %s 仍在运行（已等 %.0f 秒）→ 不重复拉起，续跑登记保留待下次处理",
                 line, wait_lock)
        return False

    take_resume(line)                       # ② 确认要拉起了，才把登记取走
    cmd = [sys.executable, str(ROOT / script)] + argv[1:]
    flags = 0
    if os.name == "nt":
        flags = 0x00000008 | 0x00000200   # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    try:
        import subprocess
        with open(LOGS_DIR / f"{line}_resume.log", "ab") as fh:
            p = subprocess.Popen(cmd, cwd=str(ROOT), stdin=subprocess.DEVNULL,
                                 stdout=fh, stderr=subprocess.STDOUT,
                                 creationflags=flags, close_fds=True)
        log.info("  ▶ %s 续跑已拉起（pid=%s，此前本轮已处理 %s 条）→ 日志 logs\\%s_resume.log",
                 line, p.pid, info.get("done"), line)
        return True
    except Exception as e:
        log.warning("  续跑拉起失败（下一轮定时会照常跑）: %s", str(e)[:80])
        return False


def yield_to_ondemand(line: str, argv: List[str], done: int = 0) -> bool:
    """定时线用：主动线在跑就登记续跑并让位。返回 True 表示本次该退出本轮。"""
    if not ondemand_running():
        return False
    log.info("  检测到主动线（群里 @ 贴链接）→ 条目边界让位，本轮先停（已处理 %s 条），稍后接着跑", done)
    request_resume(line, argv, done)
    return True


def _pid_alive(pid: int) -> bool:
    """pid 是否真活着。

    ⚠ 2026-10-26 修复：原来只要 `OpenProcess` 拿得到句柄就判活 —— pid 被系统复用、
    或进程已退出但句柄还能打开时都会误判，导致**僵尸锁把后续每一轮都挡在门外**
    （日志表现为「已有微信采集在跑，本轮不重复启动」，实际一个采集进程都没有）。
    现在再查一次退出码：只有 STILL_ACTIVE(259) 才算活着。

    ⚠ 2026-10-27 补：`OpenProcess` 失败**不能一律判死**。句柄被拒（ERROR_ACCESS_DENIED）
    常见于进程提权/沙箱/不同完整性级别，此时进程其实好好活着；一律判死会把**活锁当僵尸删掉**，
    结果两个进程同时抢同一个浏览器档案（实测表现为 persistence_context 直接被关）。
    现在只把 ERROR_INVALID_PARAMETER(87，进程不存在) 当死，其它拒绝一律保守当活。
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            h = k32.OpenProcess(0x1000, False, pid)      # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                err = ctypes.get_last_error()
                return err != 87                          # 87=参数错误（进程不存在）→ 死；其余当活
            try:
                code = wintypes.DWORD()
                if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return True                          # 查不到退出码 → 保守当活
                return code.value == 259                 # STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def read(name: str) -> Optional[Dict]:
    """读某个 flag；僵尸则删除并返回 None。"""
    p = _flag_path(name)
    if not p.exists():
        return None
    try:
        info = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        try:
            p.unlink()
        except Exception:
            pass
        return None
    age = time.time() - float(info.get("ts") or 0)
    limit = STALE_OVERRIDE.get(name, STALE_SECONDS)
    if age > limit or not _pid_alive(int(info.get("pid") or 0)):
        try:
            p.unlink()
        except Exception:
            pass
        return None
    return info


def running(name: str) -> bool:
    return read(name) is not None


def running_names() -> List[str]:
    return [n for n in FLAG_NAME if running(n)]


def higher_running(name: str) -> List[str]:
    """比本线优先级更高的、正在跑的线。"""
    me = PRIORITY.get(name, 0)
    return [n for n in running_names() if PRIORITY.get(n, 0) > me]


def other_running(name: str) -> List[str]:
    return [n for n in running_names() if n != name]


def claim(name: str) -> bool:
    """写自己的 flag。若同名已有**活进程**（自己或别的 pid）→ 拒绝（重复启动）。"""
    cur = read(name)
    if cur:
        return False
    _flag_path(name).write_text(
        json.dumps({"pid": os.getpid(), "name": name, "ts": time.time()}),
        encoding="utf-8")
    return True


def release(name: str):
    p = _flag_path(name)
    try:
        if p.exists():
            info = json.loads(p.read_text(encoding="utf-8"))
            if int(info.get("pid") or 0) == os.getpid():
                p.unlink()
    except Exception:
        pass


def wait_others_clear(name: str, timeout: float = 300.0, poll: float = 5.0) -> bool:
    """等其它线释放（抢占方用）。返回是否已清空。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not other_running(name):
            return True
        time.sleep(poll)
    return not other_running(name)


def cleanup_stale():
    for n in FLAG_NAME:
        read(n)
