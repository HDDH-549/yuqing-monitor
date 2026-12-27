# -*- coding: utf-8 -*-
"""Edge 持久上下文单例 + 风控（人机验证/登录失效）检测与退避。

硬约束：同一个 user_data_dir 同时只能存在一个 Chromium 进程，否则抢 SingletonLock
会**无声挂死**。所以全项目只从这里拿浏览器，并且由 lock.py 保证进程级互斥。
"""
import logging
import time
from pathlib import Path
from typing import Optional

from playwright.sync_api import sync_playwright

import config as cfg
import push
from paths import ROOT

log = logging.getLogger(__name__)

_PW = None
_CTX = None
# 当前使用的 profile（None=EDGE_PROFILE_DIR；"xhs"=XHS_PROFILE_DIR）
# 小红书登录态在独立的 xhs_profile 里，必须在开浏览器**之前**切换。
_PROFILE = None
_LAST_BLOCK_TS = 0.0
_BLOCK_STREAK = 0

# 验证页/风控特征
BLOCK_PATTERNS = [
    "请输入验证码", "验证码", "人机验证", "安全验证", "滑块", "拖动滑块",
    "操作过于频繁", "访问过于频繁", "请求过于频繁", "请稍后再试",
    "captcha", "verify", "unusual traffic", "登录后查看", "请先登录",
    "访问验证", "异常访问", "系统繁忙",
]


def use_profile(name: str):
    """切换 profile（'xhs' / None）。浏览器已启动时不允许切换。"""
    global _PROFILE
    if _CTX is not None:
        raise RuntimeError("浏览器已启动，无法切换 profile")
    _PROFILE = name


def current_profile() -> str:
    return _PROFILE or "edge"


def profile_dir() -> Path:
    key = "XHS_PROFILE_DIR" if _PROFILE == "xhs" else "EDGE_PROFILE_DIR"
    p = (cfg.get(key, "") or "").strip()
    if not p:
        p = (cfg.get("EDGE_PROFILE_DIR", "") or "").strip()
    return Path(p) if p else (ROOT / "edge_profile")


def _clear_singleton(d: Path):
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        f = d / name
        try:
            if f.exists() or f.is_symlink():
                f.unlink()
        except Exception:
            pass


def browser():
    """返回持久的 Edge 上下文（单例）。"""
    global _PW, _CTX
    if _CTX is not None:
        return _CTX
    d = profile_dir()
    d.mkdir(parents=True, exist_ok=True)
    _clear_singleton(d)
    if _PW is None:
        _PW = sync_playwright().start()
    log.info("启动浏览器持久上下文: %s", d)
    # EDGE_CHANNEL: msedge / chrome = 用系统已装浏览器；留空或 chromium/default = 用 Playwright 自带 Chromium
    # （服务器/Linux 上通常留空；本机 Windows 保持 msedge）
    ch = (cfg.get("EDGE_CHANNEL", "msedge") or "").strip().lower()
    kw = {}
    if ch not in ("", "chromium", "default", "none", "builtin"):
        kw["channel"] = ch
    _CTX = _PW.chromium.launch_persistent_context(
        user_data_dir=str(d),
        headless=cfg.get_int("EDGE_HEADLESS", 0) == 1,
        viewport={"width": 1400, "height": 950},
        locale="zh-CN",
        args=["--disable-blink-features=AutomationControlled"],
        **kw,
    )
    return _CTX


def page():
    ctx = browser()
    return ctx.pages[0] if ctx.pages else ctx.new_page()


def close_browser():
    global _CTX, _PW
    try:
        if _CTX is not None:
            _CTX.close()
    except Exception:
        pass
    _CTX = None
    try:
        if _PW is not None:
            _PW.stop()
    except Exception:
        pass
    _PW = None


# ── 风控检测 ────────────────────────────────────────────────
def is_blocked(page_obj, extra_text: str = "") -> bool:
    try:
        url = (page_obj.url or "").lower()
        if any(k in url for k in ("captcha", "verify", "security")):
            return True
        txt = extra_text or ""
        if not txt:
            try:
                txt = page_obj.evaluate("() => document.body ? document.body.innerText : ''") or ""
            except Exception:
                txt = ""
        txt = txt[:4000]
        return any(p in txt for p in BLOCK_PATTERNS)
    except Exception:
        return False


def note_blocked(reason: str = "", alert: bool = True, key: str = "crawl"):
    """记录一次命中：退避 + 告警 + 累计熔断计数。

    `key` = 线路名（各线单独算「连续命中」）：首次命中只跳过不推告警，
    连续 ≥ BLOCK_ALERT_AFTER(2) 次才推（2026-09-20 用户口径，push.alert_blocked）。
    """
    global _LAST_BLOCK_TS, _BLOCK_STREAK
    _LAST_BLOCK_TS = time.time()
    _BLOCK_STREAK += 1
    log.warning("命中风控/验证（第 %s 次）: %s", _BLOCK_STREAK, reason)
    if alert:
        try:
            push.alert_blocked(f"抓取命中风控/验证，已退避。原因：{reason[:120]}", line_key=key)
        except Exception:
            pass




def streak() -> int:
    return _BLOCK_STREAK


def circuit_open() -> bool:
    return _BLOCK_STREAK >= cfg.get_int("BLOCK_CIRCUIT_BREAKER", 3)


def wait_cooldown():
    left = cfg.get_int("BLOCK_COOLDOWN_SECONDS", 180) - (time.time() - _LAST_BLOCK_TS)
    if left > 0:
        log.info("退避中，等待 %.0f 秒…", left)
        time.sleep(left)


# ── 页内 fetch（拿接口 JSON，绕 CORS/签名）──────────────────
def page_fetch_json(page_obj, url: str, method: str = "GET", body: str = "",
                    headers: Optional[dict] = None, timeout: float = 20000):
    """在页面上下文里 fetch，返回解析后的 JSON（失败返回 None）。"""
    import json as _json
    opts = {"method": method, "headers": headers or {}, "credentials": "include"}
    if body:
        opts["body"] = body
    try:
        res = page_obj.evaluate(
            """async ([u, o, t]) => {
                 const ctrl = new AbortController();
                 const timer = setTimeout(() => ctrl.abort(), t);
                 try {
                   const r = await fetch(u, {...o, signal: ctrl.signal});
                   const txt = await r.text();
                   return txt;
                 } catch (e) { return null; } finally { clearTimeout(timer); }
               }""", [url, opts, timeout])
        return _json.loads(res) if res else None
    except Exception as e:
        log.debug("page_fetch_json 失败 %s: %s", url, e)
        return None
