# -*- coding: utf-8 -*-
"""按需跑一次：给定一条链接，走完整舆情流程（抓互动+评论 → 判负面 → 通报 + 证据图 → 推企微群）。

给企微机器人用：群里 @机器人 + 贴链接 → 立刻对这条链接跑一次，不依赖定时任务。

平台分流：
  · 小红书      → 直接调用 tools\\run_one_note.py（它已实现：开笔记→抓互动/评论→判负→证据图→推群）
  · 微博/抖音/快手/通用网页 → collectors.registry.fetch(url) + judge + evidence + push
  · 微信公众号   → registry 明确不支持（评论/阅读量无公开接口，需走微信客户端的 UIA 线）

用法（也能单独跑，方便调试）：
  python src\\on_demand.py <url> [--brand 知源|星核科技] [--dry]
"""
import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

SRC = Path(__file__).resolve().parent
ROOT = SRC.parent
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import config as cfg          # noqa: E402
import evidence               # noqa: E402
import judge                  # noqa: E402
import push                   # noqa: E402
import store                  # noqa: E402
from collectors import registry   # noqa: E402
from paths import OUT_DIR     # noqa: E402

ZHIPU_KW = ("知源", "ZGen", "qcode", "方启明")
MORE_KW = ("星核科技", "星核面试")
XHS_RE = re.compile(r"xiaohongshu\.com|xhslink\.com", re.I)
WX_RE = re.compile(r"mp\.weixin\.qq\.com", re.I)


def guess_brand(title: str = "", comments: List[Dict] = None, hint: str = "") -> str:
    """品牌判定：显式 hint 优先，其次按标题+评论关键词。"""
    if hint in ("知源", "星核科技"):
        return hint
    blob = (title or "") + " " + " ".join((c.get("content") or "") for c in (comments or [])[:20])
    z = any(k.lower() in blob.lower() for k in ZHIPU_KW)
    m = any(k in blob for k in MORE_KW)
    if z and not m:
        return "知源"
    if m and not z:
        return "星核科技"
    return "知源"          # 现有口径：判不出来默认知源


# ── 小红书：直接复用现成脚本 ────────────────────────────────
def _run_xhs(url: str, brand: str = "", dry: bool = False) -> Dict:
    script = ROOT / "tools" / "run_one_note.py"
    cmd = [sys.executable, str(script), url]
    if brand:
        cmd += ["--brand", brand]
    if dry:
        cmd.append("--dry")
    try:
        # ONDEMAND_HELD=1：告诉子进程「主动线标记已由本进程持有」，别重复 claim（否则子进程会自我拒绝）
        r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                           encoding="utf-8", errors="ignore", timeout=420,
                           env=dict(os.environ, ONDEMAND_HELD="1"))
        out = (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired:
        return {"ok": False, "platform": "小红书", "pushed": False,
                "msg": "处理超时（超过 7 分钟），可能被风控或页面打不开"}
    pushed = "推送结果: True" in out
    tm = re.search(r"\[one\] 标题:\s*(.+)", out)
    nm = re.search(r"\[one\] 判为负面的评论下标:\s*(\[[^\]]*\])", out)
    if "小红书线正在跑" in out:
        msg = "小红书线正在跑（撞锁），稍后再试"
    elif dry and "DRY" in out:
        msg = "DRY 模式：已完成检测，未推送"
    elif pushed:
        msg = "已推送到企微群"
    elif "没有负面" in out or "未抓到评论" in out:
        msg = "没判出负面，不通报"
    else:
        msg = "跑完了，但没有推送（详见日志）"
    return {"ok": True, "platform": "小红书", "pushed": pushed, "msg": msg,
            "title": (tm.group(1).strip() if tm else ""), "neg": (nm.group(1) if nm else ""),
            "raw": out[-1200:]}


# ── 微信链接：搜一搜粘贴链接 ────────────────────────────────
def _run_wx(url: str, brand: str = "", dry: bool = False) -> Dict:
    """公众号链接：在微信客户端「搜一搜」粘贴链接打开，读留言 + 判负面（用户 2026-10-27 口径）。"""
    script = ROOT / "tools" / "run_one_wx.py"
    cmd = [sys.executable, str(script), url]
    if brand:
        cmd += ["--brand", brand]
    if dry:
        cmd.append("--dry")
    try:
        r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                           encoding="utf-8", errors="ignore", timeout=420,
                           env=dict(os.environ, ONDEMAND_HELD="1"))
        out = (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired:
        return {"ok": False, "platform": "公众号", "pushed": False,
                "msg": "处理超时（超过 7 分钟），微信窗口可能卡住"}
    pushed = "推送结果: True" in out
    tm = re.search(r"\[wx\] 标题:\s*(.+)", out)
    em = re.search(r"\[wx\] 打开结果:.*err=(.*)", out)
    rep = re.search(r"===== 通报文案 =====\n(.+?)\n====================", out, re.S)
    if "已有主动通报在跑" in out:
        msg = "已有另一条主动线在处理，稍后重试"
    elif pushed:
        msg = "已推送到企微群"
    elif rep:
        msg = "已出稿（DRY 未推送）" if dry else "已出稿但推送失败"
    elif em and em.group(1).strip():
        msg = f"没读到文章：{em.group(1).strip()[:60]}"
    else:
        msg = "没判出负面"
    return {"ok": True, "platform": "公众号", "pushed": pushed, "msg": msg,
            "title": (tm.group(1).strip() if tm else ""),
            "report": (rep.group(1).strip() if rep else ""), "raw": out[-1200:]}


# ── 其他平台：registry + judge + evidence + push ───────────
def _run_generic(url: str, brand_hint: str = "", dry: bool = False) -> Dict:
    fn, pname = registry.route_of(url)
    if fn is None:
        return {"ok": False, "platform": pname, "pushed": False,
                "msg": f"这个平台的链接暂不支持自动抓取：{pname}"}

    res = registry.fetch(url)
    if not res or not res.get("ok"):
        return {"ok": False, "platform": res.get("platform", pname) if res else pname,
                "pushed": False,
                "msg": f"没抓到数据（{(res or {}).get('err') or '页面可能需登录/被风控'}）"}

    comments = res.get("comments") or []
    title = ""
    try:                       # 通用抓取会把正文放在 text 里，标题用首行兜底
        title = (res.get("title") or "").strip()
        if not title:
            first = (res.get("text") or "").strip().splitlines()
            title = (first[0][:60] if first else "") or url
    except Exception:
        title = url

    brand = guess_brand(title, comments, brand_hint)
    article = {"title": title, "url": url, "raw_url": url, "author": res.get("author", ""),
               "platform": res.get("platform") or pname, "summary": "", "sentiment": ""}
    neg_idx = judge.classify_negative(article, comments, brand=brand) if comments else []
    neg_idx = [i for i in neg_idx if 0 <= i < len(comments)]

    text, img, why = "", None, ""
    if neg_idx:
        if brand == "知源":
            text = judge.build_report_text_zhipu(article, res, comments, neg_idx,
                                                 seq=store.next_seq("知源"))
        else:
            text = judge.build_report_text(article, res, comments, neg_idx, brand=brand)
        try:
            img = evidence.make_evidence(
                url, [comments[i]["content"] for i in neg_idx],
                OUT_DIR / f"evidence_od_{abs(hash(url)) % 10**10}.jpg")
        except Exception:
            img = None
    else:
        body = (res.get("text") or "").strip()
        if len(body) >= 8:
            try:
                why = judge.text_subjective_negative_detail(
                    article, body, comments, sensitivity=judge.sensitivity_of(brand)) or ""
            except Exception:
                why = ""
        if why:
            text = judge.build_report_text(article, res, [], brand=brand, body_risk_reason=why)
            try:
                frag = max([x for x in re.split(r"\s+", body) if len(x) >= 8], key=len)
            except ValueError:
                frag = body[:40]
            try:
                img = evidence.make_evidence(url, [frag], OUT_DIR / f"evidence_body_{abs(hash(url)) % 10**10}.jpg")
            except Exception:
                img = None

    if not text:
        return {"ok": True, "platform": res.get("platform") or pname, "pushed": False,
                "title": title, "msg": f"没判出负面（读到评论 {len(comments)} 条）"}

    if dry:
        return {"ok": True, "platform": res.get("platform") or pname, "pushed": False,
                "title": title, "msg": "DRY 模式：判定为负面，未推送", "report": text}

    ok = push.push_report(text, img, brand=brand)
    if ok:
        try:
            store.mark_pushed(url, title, res.get("platform", ""), brand=brand)
        except Exception:
            pass
    return {"ok": True, "platform": res.get("platform") or pname, "pushed": bool(ok),
            "title": title, "brand": brand,
            "msg": "已推送到企微群" if ok else "推送失败（见日志）", "report": text}


# ── 对外入口 ────────────────────────────────────────────────
def run_url(url: str, brand: str = "", dry: bool = False) -> Dict:
    """对一条链接跑一次完整流程。返回 {ok, platform, pushed, msg, ...}。"""
    url = (url or "").strip()
    if not url.startswith("http"):
        return {"ok": False, "pushed": False, "msg": "链接格式不对"}

    # 2026-10-27 用户口径：「碰到定时线时，以主动线为先，跑完再接着跑定时线」。
    #   · 先占自己的标记 → 之后到点的定时线看到它就会**等**（lock.wait_ondemand）；
    #   · 再等定时线把浏览器让出来（同一个 profile 不能并行）；
    #   · 拿不到就把话说清楚，让用户稍后重发，而不是静默失败。
    import lock
    if not lock.ondemand_begin():
        return {"ok": False, "pushed": False,
                "msg": "已有另一条主动线在处理，请等它跑完再发"}
    try:
        wait_sec = cfg.get_float("ONDEMAND_WAIT_SCHED_SEC", 600)
        if not lock.wait_others_clear("ondemand", timeout=wait_sec):
            busy = "/".join(lock.other_running("ondemand")) or "定时任务"
            return {"ok": False, "pushed": False,
                    "msg": f"定时线（{busy}）正在跑，已等 {wait_sec/60:.0f} 分钟仍未结束，请稍后重发"}
        if XHS_RE.search(url):
            out = _run_xhs(url, brand, dry)
        elif WX_RE.search(url):
            out = _run_wx(url, brand, dry)     # 微信链接：搜一搜粘贴链接打开
        else:
            out = _run_generic(url, brand, dry)
    finally:
        lock.ondemand_end()
        # 让位的定时线：主动线跑完**立刻**拉起它们接着跑（用户 2026-10-27 要求）。
        #   · 名单含 wx（run_wechat 已支持条目边界让位）；
        #   · ⚠ 必须丢到后台线程：spawn_resume 会等被抢占的定时线释放锁（最多 60 秒），
        #     放主线程会把机器人的回复卡住一分钟。
        _resume_in_background()
    out.setdefault("url", url)
    return out


def _resume_in_background():
    """后台把让位的定时线全部拉起来，不阻塞机器人回复。"""
    import threading

    def _work():
        import lock as _lock
        for _line in ("wx", "xhs", "stream", "douyin", "weibo"):
            try:
                _lock.spawn_resume(_line)
            except Exception as e:
                try:
                    _lock.log.warning("  续跑 %s 拉起异常: %s", _line, str(e)[:80])
                except Exception:
                    pass

    threading.Thread(target=_work, name="resume-spawn", daemon=True).start()


def summary_line(r: Dict) -> str:
    """给机器人回复用的一行摘要。"""
    if not r.get("ok"):
        return f"❌ {r.get('msg', '处理失败')}\n{r.get('url', '')}"
    flag = "✅" if r.get("pushed") else "⚪"
    head = f"{flag} {r.get('platform', '')}｜{r.get('msg', '')}"
    t = (r.get("title") or "").strip()
    return head + (f"\n《{t[:40]}》" if t else "") + f"\n{r.get('url', '')}"


def main():
    ap = argparse.ArgumentParser(description="对单条链接跑一次舆情流程")
    ap.add_argument("url")
    ap.add_argument("--brand", default="", help="知源 / 星核科技；不填则按内容猜")
    ap.add_argument("--dry", action="store_true", help="只判定不推送")
    args = ap.parse_args()
    r = run_url(args.url, args.brand, args.dry)
    print(summary_line(r))
    if r.get("report"):
        print("\n===== 通报文案 =====\n" + r["report"])


if __name__ == "__main__":
    main()
