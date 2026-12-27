# -*- coding: utf-8 -*-
"""账号登录态体检：云舆（HTTP）+ 抖音/快手/微博/小红书（浏览器 profile cookie）。

两种强度：
  快速检测（默认）—— 只读浏览器 cookie 库，看关键登录 cookie 在不在、还有几天过期。
                     零网络、零浏览器、秒出结果，对正在跑的采集没有影响。
  深度检测（--deep）—— 真的开浏览器/发请求去验一遍：
                     小红书走 user/me 接口（权威）；抖音/快手/微博看是否被踢到登录页（启发式）；
                     云舆走云舆接口。会占浏览器，需要拿锁。

产物：data/session_status.json（控制台前端读它就够了）
用法：python tools/check_sessions.py [--deep] [--json]
"""
import json
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

SRC = Path(__file__).resolve().parent
ROOT = SRC.parent
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import config as cfg                      # noqa: E402
from paths import DATA_DIR                # noqa: E402

STATUS_FILE = DATA_DIR / "session_status.json"

# cookie 有效期阈值（天）
WARN_DAYS = 7.0

# 各平台的关键 cookie。required 缺一个就算掉登录；extra 只做提示。
PLATFORMS = [
    {
        "key": "yuqing", "name": "云舆（云舆）", "kind": "http",
        "desc": "主线 + 知源线的数据源（账号密码登录）",
        "line": "在跑",
    },
    {
        "key": "xhs", "name": "小红书", "kind": "cookie", "profile": "XHS_PROFILE_DIR",
        "required": ["web_session"], "extra": ["a1", "webId", "id_token"],
        "desc": "知源线抓取账号（扫码登录）", "line": "在跑",
    },
    {
        "key": "douyin", "name": "抖音", "kind": "cookie", "profile": "EDGE_PROFILE_DIR",
        "required": ["sessionid"], "extra": ["sid_guard", "ttwid", "passport_csrf_token"],
        "desc": "星核科技支线·抖音（每小时 15 分）", "line": "在跑",
    },
    {
        "key": "kuaishou", "name": "快手", "kind": "cookie", "profile": "EDGE_PROFILE_DIR",
        "required": ["kuaishou.server.webday7_st"], "extra": ["did", "kwssectoken"],
        "desc": "星核科技支线·快手（每小时 30 分）", "line": "在跑",
    },
    {
        "key": "weibo", "name": "微博", "kind": "cookie", "profile": "EDGE_PROFILE_DIR",
        "required": ["SUB"], "extra": ["SUBP", "WBPSESS"],
        "desc": "星核科技微博线（每小时 45 分）", "line": "在跑",
    },
]

# 深度检测用：平台首页 + "没登录"的特征文字
SITE_HINT = {
    "douyin": ("https://www.douyin.com/", ["扫码登录", "手机号登录", "立即登录", "登录后"]),
    "kuaishou": ("https://www.kuaishou.com/", ["扫码登录", "手机登录", "立即登录", "登录后"]),
    "weibo": ("https://weibo.com/", ["登录", "立即注册"]),
}


# ── cookie 库读取 ─────────────────────────────────────────────
def _cookie_files(profile_dir: Path):
    out = []
    for rel in ("Default/Network/Cookies", "Default/Cookies", "Network/Cookies", "Cookies"):
        p = profile_dir / rel
        if p.exists():
            out.append(p)
    return out


def _read_cookies(profile_dir: Path):
    """返回 {name: {"expires": unix 秒 or 0, "session": bool, "host": str}}（同名取最早过期那个）。"""
    found = {}
    for f in _cookie_files(profile_dir):
        tmp = None
        try:
            # 浏览器可能正开着，复制一份再读，避免 database is locked
            tmp = Path(tempfile.gettempdir()) / ("ck_%d_%s" % (int(time.time() * 1000), f.name))
            shutil.copy2(str(f), str(tmp))
            con = sqlite3.connect("file:%s?mode=ro" % str(tmp).replace("\\", "/"), uri=True)
            for host, name, exp in con.execute("select host_key, name, expires_utc from cookies"):
                if exp and exp > 0:
                    unix = exp / 1e6 - 11644473600          # Chromium epoch → unix
                    session = False
                else:
                    unix, session = 0, True
                cur = found.get(name)
                if cur is None or (not session and (cur["session"] or unix < cur["expires"])):
                    found[name] = {"expires": unix, "session": session, "host": host}
            con.close()
        except Exception as e:
            return found, "读取 cookie 库失败：%s" % e
        finally:
            if tmp and tmp.exists():
                try:
                    tmp.unlink()
                except Exception:
                    pass
    return found, ""


def _cookie_check(spec: dict):
    """返回 (status, days_left, details)。status: ok/warn/expired/unknown"""
    pdir = (cfg.get(spec["profile"], "") or "").strip()
    item = {"profile": pdir, "found": [], "missing": [], "errors": []}
    if not pdir:
        return "unknown", None, "配置里没写 %s，无法检测" % spec["profile"], item
    p = Path(pdir)
    if not p.is_dir():
        return "unknown", None, "profile 目录不存在：%s（可能没登录过 / 没迁过来）" % pdir, item

    ck, err = _read_cookies(p)
    if err:
        return "unknown", None, err, item
    if not ck:
        return "unknown", None, "profile 里没读到任何 cookie（浏览器没建过？）", item

    now = time.time()
    days = []
    for name in spec["required"]:
        c = ck.get(name)
        if not c:
            item["missing"].append(name)
            continue
        item["found"].append({"name": name, "session": c["session"],
                              "days": None if c["session"] else round((c["expires"] - now) / 86400.0, 1)})
        if not c["session"]:
            days.append((c["expires"] - now) / 86400.0)
    # 辅助 cookie 只做展示/提醒，不决定状态（避免安全类短命 cookie 误报“已过期”）
    item["extra"] = []
    for name in spec.get("extra", []):
        c = ck.get(name)
        item["extra"].append({
            "name": name, "present": bool(c),
            "days": None if (not c or c["session"]) else round((c["expires"] - now) / 86400.0, 1),
        })

    if item["missing"]:
        return "expired", None, "关键 cookie 不在：%s（大概率已掉登录，要重扫）" % ", ".join(item["missing"]), item
    if days:
        left = min(days)
        if left <= 0:
            return "expired", left, "关键 cookie 已过期（%d 天前）" % abs(int(left)), item
        if left <= WARN_DAYS:
            return "warn", left, "快到点了：还有 %.1f 天过期，建议提前重扫" % left, item
        return "ok", left, "正常，最早 %.1f 天后过期" % left, item
    return "ok", None, "正常（会话级 cookie，浏览器关掉才会失效）", item


# ── 云舆（HTTP）──────────────────────────────────────────────
def _yuqing_check():
    try:
        import yuqing
        c = yuqing.client()
        if not c.ensure_session():
            return "expired", None, "云舆登录失败（账号密码可能变了，或被限制）", {}
        data = c.list_news(cfg.get("YUQING_SCHEME_ID"), page=1, perpage=1, days_back=1)
        if data is None:
            return "warn", None, "登录 OK，但拉列表没返回数据（接口变动？）", {}
        return "ok", None, "云舆登录正常，能拉到数据", {}
    except Exception as e:
        return "unknown", None, "检测出错：%s" % str(e)[:160], {}


# ── 深度检测（真开浏览器）────────────────────────────────────
def _xhs_deep():
    import browser
    import lock
    lock.cleanup_stale()
    if not lock.claim("xhs"):
        return "unknown", "有别的小红书/更高优先级任务在跑，跳过实测"
    try:
        browser.use_profile("xhs")
        ctx = browser.browser()
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.xiaohongshu.com/explore", wait_until="domcontentloaded", timeout=45000)
        js = browser.page_fetch_json(page, "https://edith.xiaohongshu.com/api/sns/web/v2/user/me")
        d = ((js or {}).get("data")) or {}
        uid = d.get("user_id") or ""
        if uid:
            return "ok", "实测已登录：%s（%s）" % (d.get("nickname") or "?", uid)
        return "expired", "实测未登录（接口没返回 user_id），要重新扫码"
    except Exception as e:
        return "unknown", "实测出错：%s" % str(e)[:160]
    finally:
        try:
            browser.close_browser()
        except Exception:
            pass
        lock.release("xhs")


def _site_deep(key):
    url, markers = SITE_HINT[key]
    import browser
    import lock
    lock.cleanup_stale()
    if not lock.claim("stream"):
        return "unknown", "主线正在跑，跳过实测"
    try:
        browser.use_profile(None)
        ctx = browser.browser()
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        time.sleep(3)
        href = (page.url or "").lower()
        try:
            txt = page.evaluate("() => document.body ? document.body.innerText : ''") or ""
        except Exception:
            txt = ""
        if "passport" in href or "/login" in href:
            return "expired", "被跳到登录页（%s）" % href[:80]
        hit = [m for m in markers if m in txt[:6000]]
        if hit and len(txt) < 20000:
            return "warn", "首页出现「%s」字样 —— 疑似未登录（启发式，仅供参考）" % hit[0]
        return "ok", "首页正常，没看到登录提示（启发式，仅供参考）"
    except Exception as e:
        return "unknown", "实测出错：%s" % str(e)[:160]
    finally:
        try:
            browser.close_browser()
        except Exception:
            pass
        lock.release("stream")


# ── 主入口 ───────────────────────────────────────────────────
def run(deep: bool = False, only=None) -> dict:
    items = []
    for spec in PLATFORMS:
        if only and spec["key"] not in only:
            continue
        t0 = time.time()
        detail = {}
        if spec["kind"] == "http":
            status, days, msg, detail = _yuqing_check()
        else:
            status, days, msg, detail = _cookie_check(spec)

        # 深度检测：只在前一步不是"已过期"时才值得多花时间
        if deep and status != "expired":
            if spec["key"] == "xhs":
                st2, msg2 = _xhs_deep()
                status, msg = st2, msg + "；" + msg2
                days = None
            elif spec["key"] in SITE_HINT:
                st2, msg2 = _site_deep(spec["key"])
                if st2 in ("expired", "warn"):
                    status = st2 if status != "expired" else status
                msg = msg + "；" + msg2

        items.append({
            "key": spec["key"], "name": spec["name"], "desc": spec["desc"],
            "line": spec["line"], "kind": spec["kind"], "status": status,
            "daysLeft": None if days is None else round(days, 1),
            "message": msg, "detail": detail, "costMs": int((time.time() - t0) * 1000),
        })

    order = {"expired": 0, "warn": 1, "unknown": 2, "ok": 3}
    items.sort(key=lambda x: (order.get(x["status"], 9), x["key"]))
    summary = {"ok": 0, "warn": 0, "expired": 0, "unknown": 0}
    for it in items:
        summary[it["status"]] = summary.get(it["status"], 0) + 1
    result = {"ok": True, "checkedAt": int(time.time()), "deep": bool(deep),
              "summary": summary, "items": items}
    try:
        STATUS_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass
    return result


def cached() -> dict:
    try:
        return json.loads(STATUS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"ok": False, "items": [], "summary": {}, "checkedAt": 0}


ICON = {"ok": "[OK]  ", "warn": "[快到期]", "expired": "[已过期]", "unknown": "[未知]"}

if __name__ == "__main__":
    import argparse
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--deep", action="store_true", help="真开浏览器/发请求实测（慢，会占浏览器）")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    ap.add_argument("--only", default="", help="只测这些平台，逗号分隔：yuqing,xhs,douyin,kuaishou,weibo")
    a = ap.parse_args()
    only = [x.strip() for x in a.only.split(",") if x.strip()] or None
    res = run(deep=a.deep, only=only)
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        print("账号登录态体检  %s%s" % (time.strftime("%Y-%m-%d %H:%M:%S"),
                                      "（深度检测）" if a.deep else "（快速检测）"))
        print("-" * 72)
        for it in res["items"]:
            d = "" if it["daysLeft"] is None else "  剩 %.1f 天" % it["daysLeft"]
            print("%s %-14s %s%s" % (ICON.get(it["status"], "[?]"), it["name"], it["message"], d))
        s = res["summary"]
        print("-" * 72)
        print("正常 %d ｜ 快到期 %d ｜ 已过期 %d ｜ 未知 %d" % (s.get("ok", 0), s.get("warn", 0),
                                                              s.get("expired", 0), s.get("unknown", 0)))
