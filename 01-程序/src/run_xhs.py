# -*- coding: utf-8 -*-
"""小红书线入口（独立于云舆；星核科技 + 知源共用同一条线）

用法：
  python run_xhs.py [--limit 15] [--gap 4,9] [--jitter 25] [--brand 星核科技|知源]
                    [--reset-seen] [--dry]

流程：站内搜品牌词（综合前 N + 最新前 N，N=XHS_TOP_N 默认 15）→ 按 note id 去重 →
      逐条打开笔记抓互动 + 评论（**看过的也要重看**，只推【新增】负面评论）→
      评论里有【新增】负面 → 红框证据图 + 企微文字推送。
（规则书 §6/§8：没抓到评论 / 评论无负面 → 不推）
"""
import argparse
import io
import logging
import random
import sys
import time
from pathlib import Path

SRC = Path(__file__).resolve().parent
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import browser
import config as cfg
import evidence
import judge
import lock
import push
import store
from collectors import xhs
from paths import LOGS_DIR, OUT_DIR

LOGIN_KW = ("扫码登录", "登录后查看", "请先登录", "手机号登录", "立即登录")


def setup_log(name: str):
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
    sh = logging.StreamHandler(io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True))
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    fh = logging.FileHandler(LOGS_DIR / f"{name}.log", encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    return logger


log = setup_log("run_xhs")


def blocked_reason(page) -> str:
    """当前页是否被风控拦截 / 登录失效。命中返回原因串，否则 ''。"""
    try:
        if browser.is_blocked(page):
            return "风控特征命中（验证码/登录失效类文案或 URL）"
    except Exception:
        pass
    try:
        u = (page.url or "").lower()
        if any(k in u for k in ("/login", "captcha", "verify", "security-check")):
            return f"url:{page.url[:80]}"
        txt = (page.inner_text("body") or "")[:3000]
        for kw in LOGIN_KW:
            if kw in txt:
                return f"text:{kw}"
    except Exception:
        pass
    return ""



def note_fresh_enough(n) -> bool:
    """推送前时间兜底（2026-09-17 用户口径 ①：「好几次推了 2025 的」）。

    笔记发布时间必须在本线窗口内（`XHS_FETCH_DAYS` 天 + `XHS_WINDOW_TOLERANCE_HOURS`）；
    **时间未知也判 False**（2025 老帖事故正是「时间被错判/拿不到」混进来的）。
    """
    ts = float(n.get("ts") or 0)
    if not ts:
        return False
    days = cfg.get_int("XHS_FETCH_DAYS", 1)
    tol = cfg.get_float("XHS_WINDOW_TOLERANCE_HOURS", 0)
    return ts >= time.time() - (days * 86400 + tol * 3600)


def maybe_text_risk(page, n, desc, cms, inter):
    """⑥⑦ 「正文有风险但评论没负面」的观测（2026-09-15 用户要求，§7.1.3）。

    返回 True 表示已按「正文风险」处理（调用方应 continue 跳过常规路径）。
    开关：settings.env 的 XHS_TEXT_RISK_REPORT（1=开，默认开）。
    """
    if cfg.get_int("XHS_TEXT_RISK_REPORT", 1) != 1:
        return False
    # 2026-09-24 用户：「知源线不用改；星核线要改的比较多」「不管正文还是评论，有负面就报」
    #   → 知源维持原样；**星核科技的小红书也做正文风险**（知源走模板带序号，星核走通用模板 + 【正文风险】行）
    if not (desc or "").strip():
        log.info("  [正文为空，无法做正文风险判断 → 跳过]")
        return False
    art = {"title": n["title"], "url": n["url"], "raw_url": n["url"],
           "author": n["author"], "platform": "小红书", "summary": ""}
    why = ""
    try:
        why = judge.text_subjective_negative_detail(
            art, desc, cms, sensitivity=judge.sensitivity_of(n["brand"])) or ""
    except Exception as e:
        log.warning("  正文风险判定失败: %s", e)
    if not why:
        log.info("  [正文为客观陈述，不算负面 → 不提]")
        return False
    # 24h 限频同样适用
    cool = cfg.get_float("XHS_PUSH_COOLDOWN_HOURS", 24) * 3600
    last_ts = float((xhs.get_record(n["id"]) or {}).get("push_ts") or 0)
    if last_ts and cool > 0 and (time.time() - last_ts) < cool:
        log.info("  [正文风险：%sh 内已通报过 → 跳过]", int(cool // 3600))
        return True
    res = {"interaction": inter or n["interaction_card"], "comments": cms or [],
           "platform": "小红书", "ok": True}
    if (n.get("brand") or "") == "知源":
        seq = store.next_seq("知源-小红书")
        text = judge.build_report_text_zhipu_risk(art, res, seq=seq, desc=desc, reason=why)
    else:
        # 星核科技：通用模板 + 【正文风险】（2026-09-24 用户：「不管正文还是评论，有负面就报」）
        text = judge.build_report_text(art, res, [], brand=n.get("brand"),
                                       body_risk_reason=why or "正文存在风险点")
    img = None
    try:
        # 把「有风险的正文」也框出来（2026-09-17：原来传 [] 导致只能拍整屏，看不出哪里有问题）
        _mark = (desc or "").strip()[:60]
        img = evidence.make_evidence(n["url"], [_mark] if len(_mark) >= 8 else [],
                                     OUT_DIR / f"evidence_xhs_{n['id']}.jpg")
    except Exception as e:
        log.warning("  证据图失败: %s", e)
    if DRY:
        log.info("[DRY] 正文风险通报：\n%s\n（图：%s）", text, img)
        return True
    if push.push_report(text, img, brand=n["brand"]):
        store.mark_pushed(n["url"], n["title"], "小红书", brand=n["brand"])
        xhs.set_neg_keys(n["id"], set(),
                         {"pushed": 1, "cmt": len(cms or []), "neg": 0,
                          "text_risk": 1, "push_ts": time.time()})
        log.info("推送正文：\n%s", text)
        log.info("✅ 已推送（正文风险）%s", (n["title"] or "")[:30])
    return True


DRY = False          # 干跑开关（main() 里从 --dry 赋值；maybe_text_risk() 也要用）


def note_relevant(n, desc) -> bool:
    """相关性闸门：标题或正文至少要命中本品牌关键词组里的一个词。

    2026-09-16 17:39 用户给定的词组里有宽词/人名（方启明 / 沈国栋 / 林晓 / 星核 / ZGen / qcode /
    starcube），实测会帶出无关笔记（搜「知源股价」出「三花智控小跌0.21%」、搜「星核」出
    「超越星核」、搜「林晓」出「四号床铺的室友」）。开完详情页后按命中再核一道，
    无关的只记 seen、不入判定环节（防误报 + 省 LLM）。
    开关：XHS_REQUIRE_KW_MATCH（默认 1）。
    """
    if cfg.get_int("XHS_REQUIRE_KW_MATCH", 1) != 1:
        return True
    blob = (n.get("title") or "") + " " + (desc or "")
    terms = xhs.relevance_keywords(n.get("brand") or "")
    return any(t and t in blob for t in terms)


def main():
    global DRY
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--gap", default=None, help="MIN,MAX")
    ap.add_argument("--jitter", type=float, default=0.0, help="开跑前随机延迟(分钟)")
    ap.add_argument("--brand", default=None, help="星核科技 / 知源（默认两条都跑）")
    ap.add_argument("--reset-seen", action="store_true")
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args()
    DRY = bool(args.dry)

    if args.gap:
        a, b = args.gap.split(",")
        gap = (float(a), float(b))
    else:
        gap = (cfg.get_float("XHS_GAP_MIN", 4), cfg.get_float("XHS_GAP_MAX", 9))
    limit = args.limit or cfg.get_int("XHS_ROUND_LIMIT", 15)

    if args.reset_seen:
        xhs.reset_seen()

    brands = [b for b in xhs.BRANDS if (not args.brand or b[1] == args.brand)]
    push.set_brand(brands[0][1] if len(brands) == 1 else "")   # 单品牌→只发该品牌群；两品牌→全局告警
    log.info("品牌=%s | dry=%s | limit=%s | gap=%s", [b[1] for b in brands], args.dry, limit, gap)

    browser.use_profile("xhs")        # 小红书登录态在独立的 xhs_profile（必须在开浏览器前切）

    if args.jitter > 0:                     # 随机抖动：避免每天固定时刻访问（防封号）
        d = random.uniform(0, args.jitter * 60)
        log.info("抖动延迟 %.1f 分钟后开跑", d / 60)
        time.sleep(d)

    lock.cleanup_stale()
    # 2026-10-27：主动线优先 —— 定时线看到主动线在跑就等，跑完再接着跑（不跳过本轮）
    lock.wait_ondemand(timeout=cfg.get_float("SCHED_WAIT_ONDEMAND_MIN", 30) * 60, tag="xhs")
    if not lock.claim("xhs"):
        log.info("已有小红书采集在跑，本轮不重复启动")
        return
    log.info("已占位 xhs (pid=%s)", __import__("os").getpid())
    try:
        lock.wait_others_clear("xhs", timeout=300)   # 等主线/微博退出（它们会在条目边界让位）
        blocked_any = False                        # 本轮是否命中风控（2026-09-20：连续计数用）
        notes = xhs.run_once(top_n=cfg.get_int("XHS_TOP_N", 15), brands=brands,
                             days=cfg.get_int("XHS_FETCH_DAYS", 3),
                             stop_fn=lambda: lock.ondemand_running())   # 主动线抢占用：搜索阶段也能就地收手
        log.info("采集到 %s 条（去重后）", len(notes))
        # 搜索阶段就被主动线打断（或主动线刚到）→ 让位并登记续跑，别白跑这一轮
        if lock.yield_to_ondemand("xhs", sys.argv, 0):
            return

        page = browser.page()
        why = blocked_reason(page)
        if why:
            blocked_any = True
            # 首次命中只跳过；连续 ≥ BLOCK_ALERT_AFTER(2) 次才推告警（2026-09-20 用户口径）
            push.alert_blocked(f"【小红书采集】被风控拦截或登录失效：{why}\n本轮已跳过；请人工过验证码 / 重新登录。",
                               line_key="xhs")
            log.warning("被拦截/登录失效：%s → 跳过本轮", why)
            return

        seen = xhs.load_seen_ids()
        log.info("名单内笔记 %s 条（已处理过 %s 条 → 本机制下【仍会重看】）", len(notes),
                 len([n for n in notes if n["id"] in seen]))
        processed = pushed = 0
        for i, n in enumerate(notes, 1):
            if limit and processed >= limit:
                break
            # 2026-10-27：主动线优先 —— 跑到一半遇到主动线，条目边界让位，主动线跑完自动续跑
            if lock.yield_to_ondemand("xhs", sys.argv, processed):
                break
            if processed:
                time.sleep(random.uniform(*gap))
            processed += 1
            title = n["title"] or f"{n['author']}的小红书笔记"
            log.info("[%2d] %s | %s | %s | %s", i, n["brand"], title[:30],
                     n["author"][:14], n["time_text"])
            try:
                inter, cms, opened, desc = xhs.open_note(
                    page, n["url"], n["id"],
                    scrolls=cfg.get_int("XHS_COMMENT_SCROLLS", 3))   # 评论区滚几次（2026-10-27）
            except Exception as e:
                log.warning("  打开失败: %s", str(e)[:90])
                xhs.mark_seen(n["id"], {"err": 1})
                continue
            if opened and opened != n["id"]:
                log.warning("  打开的笔记 id 不符（%s），丢弃", opened)
                xhs.mark_seen(n["id"], {"mismatch": opened})
                continue

            texts = [c.get("content", "") for c in cms]
            log.info("  互动=%s | 评论=%s 条", inter or n["interaction_card"], len(texts))

            # 相关性闸门（宽词/人名会帶出无关笔记，见 note_relevant 说明）
            if not note_relevant(n, desc):
                log.info("  [跳过-与本品牌无关]（标题/正文未命中「%s」词组）", n["brand"])
                xhs.mark_seen(n["id"], {"irrelevant": 1})
                continue

            if not inter and not texts:      # 互动/评论全空 → 排查是否被拦截/掉登录
                why = blocked_reason(page)
                if why:
                    blocked_any = True
                    push.alert_blocked(f"【小红书采集】被风控拦截或登录失效：{why}\n本轮已停手；请人工过验证码 / 重新登录。",
                                       line_key="xhs")
                    log.warning("  被拦截/登录失效：%s → 停手本轮", why)
                    break
            if not texts:
                log.info("  [未抓到评论]")
                if not note_fresh_enough(n):
                    log.info("  [跳过-超出时间窗]（推送前兜底）")
                    xhs.mark_seen(n["id"], {"stale": 1})
                    continue
                if maybe_text_risk(page, n, desc, [], inter):
                    continue
                xhs.mark_seen(n["id"], {"pushed": 0, "cmt": 0})
                continue
            if not note_fresh_enough(n):
                log.info("  [跳过-超出时间窗]（推送前兜底：发帖 ts=%s）", n.get("ts"))
                xhs.mark_seen(n["id"], {"stale": 1})
                continue
            article = {"title": title, "url": n["url"], "raw_url": n["url"],
                       "author": n["author"], "platform": "小红书", "summary": "",
                       "sentiment": ""}
            neg = judge.classify_negative(article, cms, brand=n["brand"])
            if not neg:
                log.info("  [评论无负面]")
                if maybe_text_risk(page, n, desc, cms, inter):
                    continue
                xhs.set_neg_keys(n["id"], set(), {"pushed": 0, "cmt": len(texts), "neg": 0})
                continue

            # ── 「看过也要重看」＋ 只推【新增】负面评论（防重复通报）──────────
            cur_keys = {xhs.comment_key(cms[j]) for j in neg}
            old_keys = xhs.get_neg_keys(n["id"])
            if not old_keys and (store.is_pushed(n["url"]) or store.is_pushed_note(n["id"])
                                 or bool(xhs.get_record(n["id"]).get("pushed"))):
                # 历史推过但没记过评论指纹（旧版本遗留）→ 只补种，不再重复推
                xhs.set_neg_keys(n["id"], cur_keys,
                                 {"pushed": 1, "cmt": len(texts), "neg": len(neg)})
                log.info("  [跳过-早先已推过，补记评论指纹 %s 条]", len(cur_keys))
                continue
            if not (cur_keys - old_keys):
                xhs.set_neg_keys(n["id"], cur_keys,
                                 {"pushed": 1, "cmt": len(texts), "neg": len(neg)})
                log.info("  [跳过-无新增负面评论]（负面 %s 条均已在案）", len(neg))
                continue
            new_cnt = len(cur_keys - old_keys)
            # ── 同一帖 24h 内最多通报 1 次（2026-09-15 用户要求，§7.1.4）────────
            cool = cfg.get_float("XHS_PUSH_COOLDOWN_HOURS", 24) * 3600
            last_ts = float((xhs.get_record(n["id"]) or {}).get("push_ts") or 0)
            if last_ts and cool > 0 and (time.time() - last_ts) < cool:
                log.info("  [跳过-%sh 内已通报过]（新增负面 %s 条先记账）",
                         int(cool // 3600), new_cnt)
                xhs.set_neg_keys(n["id"], cur_keys,
                                 {"pushed": 1, "cmt": len(texts), "neg": len(neg), "new": new_cnt})
                continue
            # 已是「重看」而不是首次：只报【本轮新增】的那些评论（不重发整套）
            inc_idx = [j for j in neg if xhs.comment_key(cms[j]) not in old_keys]
            report_idx, note_line = (inc_idx, "") if not old_keys else \
                (inc_idx, f"接上一条，本次仅新增 {len(inc_idx)} 条负面评论（此前 {len(old_keys)} 条已在案）")
            log.info("  新增负面评论 %s 条（原有 %s）→ 推送", new_cnt, len(old_keys))
            res = {"interaction": inter or n["interaction_card"], "comments": cms,
                   "platform": "小红书", "ok": True}
            if n["brand"] == "知源":
                # 知源专用模板（§7.1.1）：MMDD评论舆情-N + 6 字段
                seq = store.next_seq("知源-小红书")   # 原子自增，避免编号重复（2026-09-15 修）
                text = judge.build_report_text_zhipu(article, res, cms, report_idx, seq=seq,
                                                     note=note_line)
            else:
                text = judge.build_report_text(article, res, cms, neg, brand=n["brand"])
            img = None
            try:
                img = evidence.make_evidence(n["url"],
                                             [cms[j]["content"] for j in report_idx],
                                             OUT_DIR / f"evidence_xhs_{n['id']}.jpg")
            except Exception as e:
                log.warning("  证据图失败: %s", e)
            if args.dry:
                log.info("[DRY] 将推送：\n%s\n（图：%s）", text, img)
                xhs.mark_seen(n["id"], {"pushed": 0, "dry": 1})
            else:
                log.info(">>> 命中负面 %s 条，立即推送（%s）", len(neg), n["brand"])
                log.info("推送正文：\n%s", text)      # 落日志便于事后审计（2026-09-17 用户反馈「安排的文案像负评」）
                if push.push_report(text, img, brand=n["brand"]):
                    pushed += 1
                    store.mark_pushed(n["url"], title, "小红书", brand=n["brand"])
                    xhs.set_neg_keys(n["id"], cur_keys,
                                     {"pushed": 1, "cmt": len(texts), "neg": len(neg),
                                      "new": new_cnt, "push_ts": time.time()})
                    log.info("✅ 已推送 %s", title[:30])
                else:
                    xhs.mark_seen(n["id"], {"pushed": 0, "err": 1})
        log.info("[xhs done] 实抓 %s 篇 | 推送 %s 条", processed, pushed)
        if not blocked_any:
            push.clear_block("xhs")          # 本轮正常跑完 → 风控连续计数归零（2026-09-20）
    finally:
        try:
            browser.close_browser()
        except Exception:
            pass
        lock.release("xhs")


if __name__ == "__main__":
    main()
