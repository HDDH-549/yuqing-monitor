# -*- coding: utf-8 -*-
"""一次性：对指定的【单条】微信链接（公众号文章）跑完整流程。

用户口径（2026-10-27）：「当发来的是微信链接，则在微信软件的搜一搜粘贴链接」——
即不走去重/不服 requests，而是**在微信客户端「搜一搜」把链接粘进去**，打开文章读
正文 + 留言 + 阅读痕迹 → 判负面 → 命中则红框证据图 + 企微推送。

特点：
  · 不进去重（强制重跑一遍，用户指定）
  · 品牌：--brand 指定；不给就按标题/留言关键词自动判（知源 / 星核科技）
  · 严守微信线红线：不 force-restart 微信、不改窗口尺寸、不用 close_tab 关搜一搜页

用法：
  python tools\\run_one_wx.py "<url>" [--dry] [--brand 知源|星核科技]
"""
import argparse
import logging
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import evidence                     # noqa: E402
import judge                        # noqa: E402
import lock                         # noqa: E402
import push                         # noqa: E402
import store                        # noqa: E402
from collectors import wechat       # noqa: E402
from paths import LOGS_DIR, OUT_DIR  # noqa: E402

ZHIPU_KW = ("知源", "ZGen", "qcode", "方启明")
MORE_KW = ("星核科技", "星核面试")


def setup_log() -> logging.Logger:
    lg = logging.getLogger()
    lg.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    lg.addHandler(sh)
    fh = logging.FileHandler(LOGS_DIR / "run_one_wx.log", encoding="utf-8")
    fh.setFormatter(fmt)
    lg.addHandler(fh)
    return lg


log = setup_log()


def guess_brand(title: str = "", comments=None, hint: str = "") -> str:
    if hint in ("知源", "星核科技"):
        return hint
    blob = (title or "") + " " + " ".join((c.get("content") or "") for c in (comments or [])[:20])
    z = any(k.lower() in blob.lower() for k in ZHIPU_KW)
    m = any(k in blob for k in MORE_KW)
    if z and not m:
        return "知源"
    if m and not z:
        return "星核科技"
    return "知源"


def _title_of(doc) -> str:
    try:
        return (wechat.page_title(doc) or "").strip()
    except Exception:
        return ""


def _ensure_all_tab(win, doc):
    """确保停在搜一搜的「全部」栏——微信链接只在这一栏最上面露出来，别的子栏看不到。

    返回（可能刷新过的）doc。两条路：
      1) tab 行可见 → 直接点「全部」；
      2) 停在「直播/听一听」这类子栏时 tab 行整个不在可访问性树里 → 走左侧导航回搜一搜首页
         （首页默认就是「全部」栏）。不调 reset_view：它会一路点后退，实测把页面点成空白。
    """
    try:
        top = wechat.window_rect(win)[1]
        for c, _ in wechat.walk(doc, 30):
            if (c.Name or "").strip() != "全部":
                continue
            r = c.BoundingRectangle
            if r.top - top > 300:          # 只在顶部 tab 行里点
                continue
            log.info("  切到「全部」栏")
            wechat._click_pt((r.left, r.top, r.right, r.bottom))
            time.sleep(1.3)
            return wechat.document(win, timeout=8.0) or doc
    except Exception as e:
        log.warning("  切「全部」栏失败: %s", str(e)[:80])

    # 兜底：左侧导航点「搜一搜」，回到首页（= 全部栏）
    try:
        if wechat._click_nav_shouyishou(win):
            log.info("  子栏里点不到「全部」→ 走左侧导航回搜一搜首页")
            time.sleep(1.6)
            return wechat.document(win, timeout=8.0) or doc
    except Exception as e:
        log.warning("  回搜一搜首页失败: %s", str(e)[:80])
    return doc


def _click_open_link(doc) -> bool:
    """点搜一搜顶部的「访问网页 / <链接>」建议条（贴链接时它就在最上面）。"""
    for c, _ in wechat.walk(doc, 30):
        nm = (c.Name or "").strip()
        if nm == "访问网页":
            r = c.BoundingRectangle
            log.info("  点最上面那条「访问网页」")
            try:
                wechat._click_pt((r.left, r.top, r.right, r.bottom))
                return True
            except Exception as e:
                log.warning("  点「访问网页」失败: %s", str(e)[:80])
                return False
    return False


def _read_after_open(win, timeout: float = 25.0) -> dict:
    """点「访问网页」后等文章页出现，读正文/留言（同标签跳转、新开标签都兼容）。"""
    t_end = time.time() + timeout
    d = None
    while time.time() < t_end:
        for cand in (wechat.all_documents(win) or []):
            t = _title_of(cand)
            if t and not t.endswith("- 搜一搜"):
                d = cand
                break
        if d is None:
            try:
                cur = wechat.document(win, timeout=2.0)
                if cur is not None and not _title_of(cur).endswith("- 搜一搜"):
                    d = cur
            except Exception:
                pass
        if d is not None:
            break
        time.sleep(1.0)
    if d is None:
        log.warning("  点开链接后没等到文章页")
        return {}
    try:
        wechat.wait_loaded(d, timeout=20)
        time.sleep(1.0)
        wechat.scroll_article_bottom(d)   # 留言抓全：滚到底（默认 12 屏）
    except Exception:
        pass
    got = wechat._read_article_window(win, d) or {}
    try:
        cms = wechat.article_comments(d) or []
    except Exception:
        cms = []
    try:
        total = wechat.comment_count(d) or 0
    except Exception:
        total = 0
    res = {"ok": True,
           "title": (got.get("page_title") or _title_of(d) or "").strip(),
           "author": got.get("author") or "",
           "time_text": got.get("time_text") or "",
           "text": got.get("text") or "",
           "comments": cms, "cmt_total": total, "doc": d, "win": win}
    log.info("  读到文章：%s | 留言=%s条/%s | 时间=%s",
             res["title"][:30], len(cms), total, res["time_text"] or "?")
    if not res["title"] and not res["text"] and not cms:
        return {}
    return res


def open_by_link(url: str) -> dict:
    """搜一搜里粘贴链接 → 打开文章 → 读正文/留言。返回
    {ok, title, author, time_text, comments, cmt_total, text, via, err}
    """
    out = {"ok": False, "title": "", "author": "", "time_text": "",
           "comments": [], "cmt_total": 0, "text": "", "via": "", "err": "",
           "doc": None, "win": None}
    win = wechat.find_window(restore=True)
    if win is None:
        out["err"] = "找不到微信窗口（可能未登录或被最小化/空壳）"
        return out
    out["win"] = win
    wechat.activate(win)
    try:
        doc = wechat.document(win, timeout=12.0)
    except Exception as e:
        out["err"] = f"拿不到微信页面控件：{str(e)[:60]}"
        return out
    if doc is None:
        out["err"] = "拿不到微信页面控件（UI 空窗，需人工点一次「发现→搜一搜」）"
        return out
    out["doc"] = doc

    # 当前若停在上次留下的文章标签上（没有搜索框）→ 切回「搜一搜」标签。
    # 只切标签，不关标签、不滚页面（用户口径：不要乱滑动）。
    try:
        if not _title_of(doc).endswith("- 搜一搜"):
            for cand in (wechat.all_documents(win) or []):
                if _title_of(cand).endswith("- 搜一搜"):
                    log.info("  切回「搜一搜」标签（当前在：%s）", _title_of(doc)[:24])
                    # 先把当前这篇（上次遗留的文章标签）关掉 → 剩下就是搜一搜，天然激活
                    try:
                        wechat.close_tab(win, doc)
                        time.sleep(1.0)
                    except Exception:
                        pass
                    wechat.activate_tab(win, cand)
                    time.sleep(1.2)
                    doc = wechat.document(win, timeout=8.0)
                    out["doc"] = doc
                    break
    except Exception as e:
        log.warning("  切回搜一搜标签失败: %s", str(e)[:80])
    if doc is None:
        out["err"] = "拿不到搜一搜页面（UI 空窗，需人工点一次「发现→搜一搜」）"
        return out

    # 粘贴前先回到「全部」栏：停在「直播/听一听」这类子栏时，search_page 自己退不出来
    doc = _ensure_all_tab(win, doc)
    out["doc"] = doc

    # 把链接粘进搜一搜（search_page 自己会处理「写值 → 读回校验」）
    if not wechat.search_page(doc, url):
        out["err"] = f"搜一搜粘贴链接后没跳转（当前页：{_title_of(doc)}）"
        return out
    wechat.wait_loaded(doc, timeout=20)
    time.sleep(1.5)

    page_title = _title_of(doc)
    out["via"] = "search->page"

    # 已经直接进了文章页（标题不再是「… - 搜一搜」）
    if not page_title.endswith("- 搜一搜") and "搜一搜" not in page_title:
        try:
            wechat.scroll_article_bottom(doc)
        except Exception:
            pass
        got = wechat._read_article_window(win, doc) or {}
        out.update({
            "ok": True,
            "title": (got.get("page_title") or page_title or "").strip(),
            "author": got.get("author") or "",
            "time_text": got.get("time_text") or "",
            "text": got.get("text") or "",
            "comments": wechat.article_comments(doc) or [],
            "cmt_total": wechat.comment_count(doc) or 0,
        })
        if not out["title"] and not out["text"] and not out["comments"]:
            out["ok"] = False
            out["err"] = "微信页面读不到内容（UI 空窗：需人工在微信点一次「发现→搜一搜」）"
        return out

    # 用户口径（2026-10-27）：贴链接后**滑到最上面，第一条就是目标文章**。
    # 实测这台客户端上，最上面那条是「访问网页 + 链接」建议条（点它＝在微信内置浏览器打开原文），
    # 下面的卡片列表反而是按关键词搜出来的无关文章 → 所以优先点「访问网页」，取不到再退回第一条卡。
    doc = _ensure_all_tab(win, doc)   # 微信链接只在「全部」栏最上面
    out["doc"] = doc
    wechat.scroll_to_top(doc, times=4)
    time.sleep(0.8)
    if _click_open_link(doc):
        art = _read_after_open(win)
        if art:
            out.update(art)
            out["via"] = "search->openlink"
            return out

    cards = []
    for fn in (wechat.parse_article_grid, wechat.parse_feed):
        try:
            cards = fn(doc) or []
        except Exception:
            cards = []
        if cards:
            break
    if not cards:
        out["err"] = "搜一搜里没找到结果卡（链接可能已删除或需要重新登录）"
        return out

    def _key(u: str) -> str:
        m = re.search(r"/s/([A-Za-z0-9_-]+)", u or "")
        return m.group(1) if m else ""

    card = cards[0]
    log.info("  第一条结果：%s", (card.get("title") or "")[:40])
    res = wechat.open_article(win, doc, card) or {}
    got_url = (res.get("url") or "").strip()
    if got_url and _key(got_url) and _key(url) and _key(got_url) != _key(url):
        out["title"] = (card.get("title") or "").strip()
        out["err"] = f"第一条打开的不是这条链接（{got_url}）"
        return out

    out.update({
        "ok": bool(res),
        "title": (card.get("title") or "").strip(),
        "author": (card.get("author") or "").strip(),
        "time_text": res.get("time_text") or "",
        "text": res.get("text") or "",
        "comments": res.get("comments") or [],
        "cmt_total": res.get("cmt_total") or 0,
        "via": "search->first",
    })
    if not res:
        out["err"] = "点开文章失败（标签未就绪或窗口状态退化）"
    return out


def _close_article_tab(got: dict) -> None:
    """读完把文章标签关掉，只留搜一搜页（下次直接能粘链接；不碰搜一搜标签）。"""
    win, d = got.get("win"), got.get("doc")
    if not win or not d:
        return
    try:
        if _title_of(d) and not _title_of(d).endswith("- 搜一搜"):
            wechat.close_tab(win, d)
            log.info("  文章标签已关闭（只留搜一搜）")
    except Exception as e:
        log.debug("  关文章标签失败: %s", str(e)[:60])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--brand", default="")
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args()

    url = args.url.strip()
    print("[wx] url =", url, "| dry =", args.dry, flush=True)

    # 主动线优先：与小红书同款标记（微信线不抢浏览器，但要让定时线先让路）
    inherited = os.environ.get("ONDEMAND_HELD") == "1"
    if not inherited and not lock.ondemand_begin():
        print("[wx] 已有主动通报在跑，稍后重试")
        return
    try:
        got = open_by_link(url)
        print("[wx] 打开结果: ok=%s via=%s err=%s" % (got["ok"], got["via"], got["err"]), flush=True)
        print("[wx] 标题:", got["title"])
        print("[wx] 作者:", got["author"], "| 时间:", got["time_text"])
        # 留言正文：article_comments 把内容放在 `text`（不是 content）→ 统一成 content 给判定用
        cms = []
        for c0 in (got["comments"] or []):
            txt = (c0.get("content") or c0.get("text") or "").strip()
            if not txt:
                continue
            cms.append({"content": txt, "user": c0.get("user") or "",
                        "time_text": c0.get("time_text") or "",
                        "region": c0.get("region") or "", "rect": c0.get("rect")})
        print("[wx] 留言 %s 条（页面显示 %s）" % (len(cms), got["cmt_total"]))
        for i, c in enumerate(cms[:25], 1):
            print("   #%02d %s | %s" % (i, (c.get("user") or "")[:12], (c.get("content") or "")[:90]))

        if not got["ok"]:
            print("[wx] 没读到文章 → 按规则不出评论判定")
            return

        brand = guess_brand(got["title"], cms, args.brand)
        print("[wx] 品牌判定 =", brand)

        article = {"title": got["title"] or url, "url": url, "raw_url": url,
                   "author": got["author"], "platform": "公众号",
                   "summary": "", "sentiment": ""}
        res = {"interaction": {"评论": got["cmt_total"]} if got["cmt_total"] else {},
               "comments": cms, "platform": "公众号", "ok": True}

        def _seq() -> int:
            return store.peek_seq("知源-微信") if args.dry else store.next_seq("知源-微信")

        neg = judge.classify_negative(article, cms, brand=brand) if cms else []
        print("[wx] 判为负面的留言下标:", neg)
        text, img = "", None
        if neg:
            if brand == "知源":
                seq = _seq()
                text = judge.build_report_text_zhipu(article, res, cms, neg, seq=seq, channel="微信")
            else:
                text = judge.build_report_text(article, res, cms, neg, brand=brand)
            try:
                frag = [cms[j].get("content", "") for j in neg]
                img = wechat.shot_comments_evidence(got.get("doc"), frag,
                                                    str(OUT_DIR / "evidence_wx_one.jpg"),
                                                    win=got.get("win"))
                print("[wx] 证据图:", img)
            except Exception as e:
                print("[wx] 证据图失败:", str(e)[:100])
        else:
            why = ""
            body = (got["text"] or "").strip()
            if len(body) >= 8:
                try:
                    why = judge.text_subjective_negative_detail(
                        article, body, cms, sensitivity=judge.sensitivity_of(brand)) or ""
                except Exception:
                    why = ""
            print("[wx] 正文风险:", why or "无")
            if why:
                if brand == "知源":
                    seq = _seq()
                    text = judge.build_report_text_zhipu_risk(
                        article, res, seq=seq, desc=body, reason=why, channel="微信")
                else:
                    text = judge.build_report_text(article, res, [], brand=brand, body_risk_reason=why)
            if why:
                try:
                    parts = [x for x in re.split(r"[。！？!?\n]+", body) if len(x.strip()) >= 8]
                    frag = max(parts, key=len)[:60] if parts else body[:60]
                    img = wechat.shot_text_evidence(got.get("doc"), frag,
                                                    str(OUT_DIR / "evidence_wx_body.jpg"),
                                                    win=got.get("win"))
                    print("[wx] 正文证据图:", img)
                except Exception as e:
                    print("[wx] 正文证据图失败:", str(e)[:100])
            else:
                # 用户口径（2026-10-27）：**无论如何都要按模板出稿**，判不出负面就 FM总量=0 照样给
                print("[wx] 评论/正文均无负面 → 仍按模板出稿（FM=0）")
                if brand == "知源":
                    seq = _seq()
                    text = judge.build_report_text_zhipu(article, res, cms, [], seq=seq, channel="微信")
                else:
                    text = judge.build_report_text(article, res, cms, [], brand=brand)

        print("\n===== 通报文案 =====\n%s\n====================" % text, flush=True)
        if args.dry:
            print("[wx] DRY：不推送")
            _close_article_tab(got)
            return
        if push.push_report(text, img, brand=brand):
            store.mark_pushed(url, article["title"], "公众号", brand=brand)
            print("[wx] 推送结果: True")
        else:
            print("[wx] 推送结果: False")
    finally:
        if not inherited:
            lock.ondemand_end()
            # 2026-10-27 修复：补上 "wx" —— 本脚本自己就是主动线，收尾时若不拉起 wx，
            # 让位登记（.resume_wx.json）会永久滞留，定时线再也接不上（15:09 轮已踩过）。
            for _line in ("wx", "xhs", "stream", "douyin", "weibo"):
                try:
                    lock.spawn_resume(_line)
                except Exception:
                    pass


if __name__ == "__main__":
    main()
