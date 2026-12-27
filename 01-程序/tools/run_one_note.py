# -*- coding: utf-8 -*-
"""一次性：对指定的【单条】小红书笔记跑完整流程
   打开笔记 → 抓真实互动 + 评论区 → 判负面 → 命中则红框证据图 + 推企微。

特点：
  · **不进去重**（强制重跑一遍，用户指定）
  · **不影响别的线**：仍走 xhs 锁，与主线/微博串行（防抢 SingletonLock）
  · 品牌：--brand 指定；不给就按标题/评论关键词自动判（知源 / 星核科技）

用法：
  python tools/run_one_note.py "<url>" [--dry] [--brand 知源|星核科技|小红书]
"""
import argparse
import os
import random
import re
import sys
import time
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import browser  # noqa: E402
import evidence  # noqa: E402
import judge  # noqa: E402
import lock  # noqa: E402
import push  # noqa: E402
import store  # noqa: E402
from collectors import xhs  # noqa: E402
from paths import OUT_DIR  # noqa: E402

NOTE_ID_RE = re.compile(r"/explore/([0-9a-fA-F]+)")
ZHIPU_KW = ("知源", "ZGen", "zhipu", "ChatZGen", "上市", "港股")
MORE_KW = ("星核科技", "星核", "MTT", "GPU", "显卡", "国产算力")


def note_id(url: str) -> str:
    m = NOTE_ID_RE.search(url)
    return m.group(1) if m else ""


def guess_brand(title: str, comments) -> str:
    blob = (title or "") + " " + " ".join((c.get("content") or "") for c in comments[:20])
    if any(k in blob for k in ZHIPU_KW) and not any(k in blob for k in MORE_KW):
        return "知源"
    if any(k in blob for k in MORE_KW) and not any(k in blob for k in ZHIPU_KW):
        return "星核科技"
    return "知源"      # 当前阶段默认知源


def page_meta(page):
    try:
        return page.evaluate("""() => {
          const t = e => e ? (e.innerText||'').trim() : '';
          const pick = sels => { for (const s of sels) { const e = document.querySelector(s); if (e && t(e)) return t(e); } return ''; };
          return {
            title: pick(['#detail-title', '.note-content .title', 'div.title', 'h1']),
            author: pick(['.author-container .username', '.author-wrapper .name', '.username',
                          '.author-container .name', '#userPageContainer .username']),
            url: location.href
          };
        }""")
    except Exception as e:
        return {"title": "", "author": "", "url": "", "err": str(e)[:80]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--brand", default=None)
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--gap", type=float, default=0.0)
    args = ap.parse_args()

    url = args.url.strip()
    nid = note_id(url)
    print("[one] url =", url)
    print("[one] note id =", nid, "| dry =", args.dry)

    browser.use_profile("xhs")
    lock.cleanup_stale()
    # 主动线优先（2026-10-27 用户口径）：先占 ondemand 标记 → 定时线在条目边界让位 → 跑完再拉起定时线续跑。
    # 被 on_demand.py 拉起时（ONDEMAND_HELD=1）标记已由父进程持有，这里不再重复 claim。
    inherited = os.environ.get("ONDEMAND_HELD") == "1"
    if not inherited and not lock.ondemand_begin():
        print("[one] 已有主动通报在跑，稍后重试")
        return
    try:
        if not lock.wait_others_clear("ondemand", timeout=600):
            print("[one] 定时线 10 分钟内未让位（可能卡在长任务），本轮放弃，稍后重试")
            return
        page = browser.page()
        t0 = time.time()
        # 评论要抓全：等待 6s + 向下滚 3 次（与定时线同一套，别为了快把评论削掉）
        inter, cms, opened, desc = xhs.open_note(page, url, nid, wait=6000, scrolls=3)
        meta = page_meta(page)
        print("[one] 打开耗时 %.1fs | opened=%s" % (time.time() - t0, opened))
        print("[one] 标题:", meta.get("title"))
        print("[one] 作者:", meta.get("author"))
        print("[one] 互动:", inter)
        print("[one] 评论 %s 条" % len(cms))
        for i, c in enumerate(cms[:25], 1):
            print("   #%02d %s | %s" % (i, (c.get("user") or "")[:12], (c.get("content") or "")[:90]))

        brand = args.brand or guess_brand(meta.get("title") or "", cms)
        print("[one] 品牌判定 =", brand)

        article = {"title": meta.get("title") or f"{meta.get('author')}的小红书笔记",
                   "url": url, "raw_url": url, "author": meta.get("author") or "",
                   "platform": "小红书", "summary": "", "sentiment": ""}
        res = {"interaction": inter, "comments": cms, "platform": "小红书", "ok": True}
        neg = judge.classify_negative(article, cms, brand=brand) if cms else []
        print("[one] 判为负面的评论下标:", neg)
        for j in neg:
            print("   ✗", (cms[j].get("content") or "")[:110])

        # 用户口径（2026-10-27）：**无论如何都按模板出稿**；评论没负面就再看正文风险
        # 干跑只预览下一个号（不占号），真推才自增，避免反复试跑把编号吃空
        def _seq() -> int:
            return store.peek_seq("知源-小红书") if args.dry else store.next_seq("知源-小红书")

        text, why = "", ""
        if neg:
            if brand == "知源":
                text = judge.build_report_text_zhipu(article, res, cms, neg,
                                                     seq=_seq())
            else:
                text = judge.build_report_text(article, res, cms, neg, brand=brand)
        else:
            body = (desc or "").strip()
            if len(body) >= 8:
                try:
                    why = judge.text_subjective_negative_detail(
                        article, body, cms, sensitivity=judge.sensitivity_of(brand)) or ""
                except Exception:
                    why = ""
            print("[one] 正文风险:", why or "无")
            if why:
                if brand == "知源":
                    text = judge.build_report_text_zhipu_risk(
                        article, res, seq=_seq(), desc=body, reason=why)
                else:
                    text = judge.build_report_text(article, res, [], brand=brand,
                                                   body_risk_reason=why)
            else:
                print("[one] 评论/正文均无负面 → 仍按模板出稿（FM=0）")
                if brand == "知源":
                    text = judge.build_report_text_zhipu(article, res, cms, [],
                                                         seq=_seq())
                else:
                    text = judge.build_report_text(article, res, cms, [], brand=brand)
        print("\n===== 通报文案 =====\n%s\n====================" % text)

        img = None
        try:
            if neg:
                targets = [cms[j]["content"] for j in neg]
            else:
                # 正文风险：框正文里那句「不对的话」（整段里挑最长的短句给截图定位用）
                body = (desc or "").strip()
                parts = [x for x in re.split(r"[。！？!?\n]+", body) if len(x.strip()) >= 8]
                targets = [max(parts, key=len)[:60]] if parts else ([body[:60]] if body else [])
            img = evidence.make_evidence(url, targets,
                                         OUT_DIR / f"evidence_xhs_{nid}.jpg")
            print("[one] 证据图:", img)
        except Exception as e:
            print("[one] 证据图失败:", str(e)[:120])

        if args.dry:
            print("[one] DRY：不推送")
            return
        ok = push.push_report(text, img, brand=brand)
        print("[one] 推送结果:", ok)
        if ok:
            store.mark_pushed(url, article["title"], "小红书", brand=brand)
            print("[one] 已记入 pushed（品牌=%s）" % brand)
    finally:
        try:
            browser.close_browser()
        except Exception:
            pass
        if not inherited:
            lock.ondemand_end()
            # 让位的定时线：主动线跑完接着跑（谁登记了续跑就拉谁）。
            # 2026-10-27 修复：补上 "wx" —— run_wechat 已支持让位并登记 .resume_wx.json。
            for _line in ("xhs", "stream", "douyin", "weibo", "wx"):
                try:
                    lock.spawn_resume(_line)
                except Exception:
                    pass


if __name__ == "__main__":
    main()
