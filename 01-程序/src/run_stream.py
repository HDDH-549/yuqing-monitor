# -*- coding: utf-8 -*-
"""云舆线入口（主线「舆情系统·其它平台兜底」/ 抖音支线 / 快手支线 / 微博支线）。

用法：
  python run_stream.py [--hosts douyin|kuaishou|weibo|others|all]
                       [--lock stream|douyin|kuaishou|weibo] [--jitter 5]
                       [--limit 15] [--gap 4,9] [--brand 星核科技] [--dry]

2026-09-15 重新分线（用户口径）：主线 = **舆情系统**（`--hosts others`，其它平台/网站兜底，每 5 分钟）；
抖音 / 快手 / 微博 各为**独立支线**（各自一条 cron，各用自己的 lock，每 30 分钟）。
互斥优先级见 `lock.py`：xhs(5) > weibo(4) > douyin(3) > kuaishou(2) > stream(1)。

流程：云舆近 3 天「负面」列表（核心平台再加一份「中性」池、本地重判）→ 平台分流
      （核心平台 / 其它仅太离谱）→ 进原文页抓互动+评论 → 判负面 → 按模板推「文字 + 红框证据图」。
"""
import argparse
import io
import random
import re
import sys
import time
from datetime import datetime
from pathlib import Path

SRC = Path(__file__).resolve().parent
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import browser
import config as cfg
import emotion_cache
import evidence
import judge
import lock
import media_lib
import push
import store
import weibo_search
import yuqing
from collectors import base, registry
from paths import LOGS_DIR, OUT_DIR

HOST_GROUPS = {
    "weibo": ["weibo.com", "m.weibo.cn"],
    "douyin": ["douyin.com", "iesdouyin.com"],
    "kuaishou": ["kuaishou.com"],
    "others": [],          # 占位：表示"其它平台（仅太离谱，已在候选阶段筛过）"
}

# hosts 组 → 云舆平台码（**中性池**专用；实测只有这两类里可能含核心平台）
#   weibo → 全是微博；video → 抖音/快手/视频号/B站…（再用本地域名过滤）
#   others → 网页/APP/论坛（2026-09-23 用户：「希望能吞的数据量能大一些，比如把中性的也看一下」）
GROUP_CODES = {"weibo": ["weibo"], "douyin": ["video"], "kuaishou": ["video"],
               "others": ["web", "app", "bbs"]}


def setup_log(name: str):
    import logging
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


def add_line_log(name: str):
    """再挂一份「按线条命名」的日志文件：`run_stream_<lock>.log`。

    合并日志里看不出一条记录属于主线还是微博线（本次排查就卡在这），故按锁名分文件。
    """
    import logging
    fh = logging.FileHandler(LOGS_DIR / f"run_stream_{name}.log", encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))
    logging.getLogger().addHandler(fh)


log = setup_log("run_stream")


def host_allowed(url: str, hosts) -> bool:
    if not hosts:
        return True
    low = url.lower()
    for h in hosts:
        for d in HOST_GROUPS.get(h, [h]):
            if d and d in low:
                return True
    if "others" in hosts and not registry.is_core_host(url):
        return True
    return False


def is_xhs(url: str) -> bool:
    return any(d in url.lower() for d in ("xiaohongshu.com", "xhslink.com"))


# ── 时间闸门（2026-09-16 用户口径：一周前的不推，近三天可以）──
# ⚠ 云舆的 `newsPosttime` 是**入库时间**不是原贴发布时间（实测一条 09-07 的抖音
#   被判成 09-13），所以只凭云舆会推出老帖。抖音的 aweme_id 高 32 位就是发布秒数，
#   不用请求页面就能先筛一道。
def guess_post_ts(url: str):
    """不请求页面就能估出的发布时间（目前只对抖音有效）。"""
    m = (re.search(r"douyin\.com/(?:video|note)/(\d+)", url or "")
         or re.search(r"modal_id=(\d+)", url or ""))
    if not m:
        return None
    try:
        return int(m.group(1)) >> 32
    except Exception:
        return None


def too_old(ts, key: str, default: float) -> bool:
    """发布时间超过阈值（天）→ True；时间未知 → False（宁可放行，不因拿不到时间就丢）。"""
    days = cfg.get_float(key, default)
    if days <= 0:
        return False
    age = base.age_days(ts)
    return age >= 0 and age > days


def fresh_negatives(neg_idx, comments):
    """只保留发布时间在近 `COMMENT_MAX_AGE_DAYS` 天内的负面评论（拿不到时间的保留）。"""
    days = cfg.get_float("COMMENT_MAX_AGE_DAYS", 3)
    if days <= 0:
        return list(neg_idx)
    keep, dropped = [], 0
    for i in neg_idx:
        ts = (comments[i] or {}).get("ts")
        age = base.age_days(ts)
        if age >= 0 and age > days:
            dropped += 1
            continue
        keep.append(i)
    if dropped:
        log.info("剔除 %s 条过旧评论（>%s 天）", dropped, days)
    return keep


def rejudge_codes(hosts) -> list:
    """中性池要拉的云舆平台码（只有可能含核心平台的 weibo / video 两类）。"""
    if not hosts:
        return ["weibo", "video"]
    codes = []
    for h in hosts:
        for c in GROUP_CODES.get(h, []):
            if c not in codes:
                codes.append(c)
    return codes


def prefilter_rejudge(arts, brand: str, hosts, allow_others: bool = False) -> set:
    """对云舆标「中性」的**核心平台**（及 2026-09-23 起的其它平台）条目做本地情感重判
    （§2.3，用户 2026-09-16 口径 B；用户 2026-09-23：「把中性的也看一下」）。

    `allow_others=True` 时（主线）：不过滤域名，网页/APP/论坛的中性条目也送审；
    微信域名跳过（归微信线）、东财/雪球/股吧跳过（2026-09-23 用户：这三个直接过滤不管），其余财经平台正常送审。

    返回「本地判为负面」的 url 集合（后续当负面走完整流程）；
    结论写入 `data/emotion_cache.json`，避免每条每小时重复烧 LLM。
    """
    if cfg.get_int("LOCAL_EMOTION_REJUDGE", 1) != 1 or not arts:
        return set()
    neg, todo, hit, titles = set(), [], 0, set()
    for a in arts:
        url = a["url"]
        if is_xhs(url):
            continue
        if not registry.is_core_host(url):
            if not allow_others:
                continue
            low = url.lower()
            if "weixin.qq.com" in low or "channels.weixin" in low:
                continue                      # 微信归微信线
        if not allow_others and hosts and not host_allowed(url, hosts):
            continue
        if media_lib.is_finance_blocked(url, a.get("platform", "")):
            continue                      # 东财/雪球/股吧：一律不看（2026-09-23 用户口径）
        if store.is_seen(url) or store.is_pushed(url):
            continue
        v = emotion_cache.get(url)
        if v == "neg":                 # 已判过且为负面 → 直接当负面（不受标题去重影响）
            neg.add(url)
            continue
        if v == "neu":                 # 已判过且为中性 → 不再烧 LLM
            hit += 1
            continue
        # 未判过 → 送审；同题只送一次（微博上一稿会被几十个号转发，否则额度全浪费）
        tk = title_key(a.get("title", ""))
        if tk and tk in titles:
            continue
        if media_lib.is_fin_noise(a.get("title", ""), a.get("summary", "")):
            continue
        if tk:
            titles.add(tk)
        todo.append(a)
    todo = todo[: cfg.get_int("LOCAL_REJUDGE_LIMIT", 30)]
    if todo:
        idx = judge.rejudge_negative_batch(todo, brand=brand)
        if idx is None:
            log.warning("本地情感重判：LLM 失败 → 本轮不写缓存（送审 %s 条）", len(todo))
        else:
            idxset = set(idx)
            for i, a in enumerate(todo):
                emotion_cache.put(a["url"], "neg" if i in idxset else "neu")
            neg |= {todo[i]["url"] for i in idx}
            log.info("本地情感重判：送审 %s 条 → 负面 %s 条（缓存命中中性 %s，缓存累计 %s）",
                     len(todo), len(idx), hit, emotion_cache.stats())
    return neg


def others_brand_neg(a) -> bool:
    """其它平台「放宽闸门」。

    2026-09-17 提出：非核心平台上，标题/摘要**同时**命中「品牌词 + 负面词」就放行；
    **2026-10-14 用户「降低「其它平台」门槛」** → 去掉「负面词」这一半要求：只要
    标题/摘要**命中品牌词**即放行（云舆已按情感=负面筛过，命中品牌词即视为本品牌负面）。
    （太离谱 / 重要媒体名单 两条独立放行仍保留。）
    放行≠通报：照旧开原文页抓互动+评论，评论或正文有负面才推（judge.decide / 正文风险）。
    """
    if cfg.get_int("OTHERS_RELAX_BRAND_NEG", 1) != 1:
        return False
    text = f"{a.get('title') or ''} {a.get('summary') or ''}"
    kws = cfg.get_list("OTHERS_BRAND_KEYWORDS") or [cfg.get("TARGET_KEYWORD", "星核科技")]
    return any(k and k in text for k in kws)


def brand_relevant(a, res) -> bool:
    """相关性闸门（2026-09-17 用户口径 ②：微博/抖音/快手里「其实是别家/行业内容」的别推）。

    抓完原文后，正文（平台帖文 + 云舆标题/摘要）必须命中本品牌关键词；
    否则视为「不是本品牌的帖」→ 不入判定、不推（用户举例：微博搜出来的一条其实是知源的）。
    拿不到任何正文文本时不拦（宁可放行，不因拿不到文本就把真候选丢掉）。
    """
    if cfg.get_int("BRAND_RELEVANCE", 1) != 1:
        return True
    kws = cfg.get_list("BRAND_RELEVANCE_KEYWORDS") or [cfg.get("TARGET_KEYWORD", "星核科技")]
    text = " ".join([(a.get("title") or ""), (a.get("summary") or ""), (res.get("text") or "")])
    if not text.strip():
        return True
    return any(k and k in text for k in kws)


def push_age_ok(res) -> bool:
    """推送前时间兜底（2026-09-17 用户口径 ①：老帖（如 2025 年的）不要推）。

    真正推送前再核一次原贴发布时间（平台权威值）；拿不到时间的放行。
    """
    days = cfg.get_float("POST_MAX_AGE_DAYS", 7)
    if days <= 0 or not res.get("ts"):
        return True
    age = base.age_days(res.get("ts"))
    if age >= 0 and age > days:
        log.warning("推送前时间闸门：帖子已 %.1f 天（>%s）→ 丢弃不推", age, days)
        return False
    return True


def title_key(title: str) -> str:
    import re as _re
    return _re.sub(r"[^\w\u4e00-\u9fff]", "", title or "")[:24]


def fetch_search_candidates(keyword: str, hosts) -> list:
    """微博站内搜索当候选（用户 2026-09-16：「微博应该比较多，可以手动搜而不是走舆情」）。

    搜索页自带时间窗（近 `FETCH_DAYS_BACK` 天）→ 搜到的都是新帖；
    逐条仍走 `collectors/weibo.py` 抓互动+评论，推不推**看评论区有没有新负面**。

    2026-09-17 用户（选「加深」）：
      · **主词**（`WEIBO_SEARCH_KEYWORDS` 第一个）：搜「综合 + 最新」两栏、每栏 `WEIBO_SEARCH_PAGES`(4) 页；
      · **补充词**（若有）：只搜「综合」、每词 `WEIBO_SEARCH_PAGES_EXTRA`(1) 页；
      · 各词结果按 bid 合并去重。主词被风控 → 返回 None（调用方回退云舆）；
        补充词被风控 → 只跳过该词，不影响本轮。

    2026-09-19 09:28 用户：「星核微博只搜『星核科技』关键词就行了，那些什么『割韭菜』
      『骗局』通通不要」→ `WEIBO_SEARCH_KEYWORDS` 只剩主词 `星核科技`（补充词组合已删），
      因此单轮页面加载量回到「主词 2 栏 × 4 页」，耗时与封号风险都降。
    返回 None = 搜索不可用（风控/打不开），调用方回退到云舆。
    """
    days = cfg.get_int("FETCH_DAYS_BACK", 3)
    kws = cfg.get_list("WEIBO_SEARCH_KEYWORDS") or [keyword]
    items, seen_bid = [], set()
    for i, kw in enumerate(kws):
        if i == 0:
            got = weibo_search.search(kw, days=days, max_pages=cfg.get_int("WEIBO_SEARCH_PAGES", 4),
                                      sorts=("", "xsort=time"))
        else:
            got = weibo_search.search(kw, days=days,
                                      max_pages=cfg.get_int("WEIBO_SEARCH_PAGES_EXTRA", 1),
                                      sorts=("",))
        if got is None:
            if i == 0:
                return None                     # 主词都搜不了 → 风控，回退云舆
            log.warning("微博补充词「%s」搜索不可用（风控）→ 跳过该词", kw)
            continue
        for it in got:
            if it["bid"] not in seen_bid:
                seen_bid.add(it["bid"])
                items.append(it)
    limit = cfg.get_int("WEIBO_SEARCH_LIMIT", 20)
    skipped = {"已处理": 0, "超单轮上限": 0}
    out = []
    for it in items:
        url = it["url"]
        if store.is_seen(url) or store.is_pushed(url):
            skipped["已处理"] += 1
            continue
        if len(out) >= limit:
            skipped["超单轮上限"] += 1
            continue
        out.append({"title": "", "url": url, "raw_url": url, "author": "",
                    "platform": "微博", "summary": "", "sentiment": "中性(站内搜索)",
                    "_search": True, "_local_neg": True, "_bid": it.get("bid", "")})
    log.info("%s 站内搜索候选 %s 篇（共搜到 %s 条 / %s 个词）| 跳过 %s",
             keyword, len(out), len(items), len(kws), skipped)
    return out


def fetch_candidates(brand_scheme: str, brand: str, hosts) -> list:
    days = cfg.get_int("FETCH_DAYS_BACK", 3)
    # 服务端就筛「负面」——我们只处理负面，量从 ~2000 降到 ~60，不再全量拉取
    arts = yuqing.fetch(brand_scheme, brand, days_back=days, emotions=["负面"])
    arts = list(arts)
    # 核心平台：云舆标「中性」的也拉回来自己重判（§2.3，用户 2026-09-16 口径 B）
    # ⚠ 必须**分两次拉**：实测 emotions=["中性","负面"] 一起传会被服务端截断（负面只剩 16 条）
    neu = []
    codes = rejudge_codes(hosts) if cfg.get_int("LOCAL_EMOTION_REJUDGE", 1) == 1 else []
    allow_others = bool(hosts) and "others" in (hosts or []) \
        and cfg.get_int("LOCAL_REJUDGE_OTHERS", 1) == 1
    if codes:
        neu = yuqing.fetch(brand_scheme, brand, days_back=days, emotions=["中性"],
                           platforms=codes, max_pages=cfg.get_int("LOCAL_REJUDGE_MAX_PAGES", 8))
    local_neg = prefilter_rejudge(neu, brand, hosts, allow_others=allow_others)
    if neu:
        arts += neu
    out = []
    relaxed = []                      # 按「品牌词+负面词」放宽放行的其它平台条目（仅记日志用）
    relaxed_neu = []                  # 其它平台「中性池重判为负面」放行的条目（2026-09-23）
    seen_titles = set()
    seen_urls = set()
    skipped = {"非负面": 0, "财经": 0, "已处理": 0, "小红书": 0, "平台不符": 0,
               "其它平台不抓": 0, "同题重复": 0, "微信(二期)": 0, "财经水文": 0,
               "内容过旧": 0}
    for a in arts:
        url = a["url"]
        if "负" not in (a.get("sentiment") or ""):
            # `_search`（微博站内搜索）一律算候选：推不推看评论区，不看云舆标签
            if not a.get("_search") and url not in local_neg:
                skipped["非负面"] += 1
                continue
            a["_local_neg"] = True          # 本地重判为负面 → 与云舆负面同等对待
        tk = title_key(a.get("title", ""))
        if url in seen_urls:
            skipped["同题重复"] += 1
            continue
        if tk and tk in seen_titles:
            skipped["同题重复"] += 1
            continue
        if is_xhs(url):
            skipped["小红书"] += 1
            continue
        if media_lib.is_finance_blocked(url, a.get("platform", "")):
            # 2026-09-23 用户：「只有东方财富 雪球 股吧三个平台直接过滤不管，其它财经平台正常看，
            #   主要还是看舆情平台」——本日早间（v4.0.50）的「财经源放宽（严重词/品牌词+负面词放行）」
            #   已作废：这三个平台（东财全站 + 雪球 + 股吧）**一律丢**，不给放宽；
            #   其余财经平台（同花顺/腾讯自选股/天天基金/choice/万得…）不再特殊对待，走正常闸门。
            skipped["财经"] += 1
            continue
        if store.is_seen(url) or store.is_pushed(url):
            skipped["已处理"] += 1
            continue
        if "weixin.qq.com" in url.lower() or "channels.weixin" in url.lower():
            skipped["微信(二期)"] = skipped.get("微信(二期)", 0) + 1
            continue
        if hosts and not host_allowed(url, hosts):
            skipped["平台不符"] += 1
            continue
        if too_old(guess_post_ts(url), "POST_MAX_AGE_DAYS", 7):   # 抖音：id 里就有发布时间
            skipped["内容过旧"] += 1
            continue
        if not registry.is_core_host(url):
            # 2026-09-23（用户：「把中性的也看一下」）：其它平台的**中性池本地重判为负面** → 直接放行，
            #   不再要求「太离谱/品牌词+负面词」（LLM 已经确认是负面；放行≠通报，仍要抓到新负面评论才推）
            if a.get("_local_neg"):
                relaxed_neu.append(a)
            else:
              # 其它平台：财经通稿水文直接丢（作者常挂名单内媒体名，会绕过财经域名过滤）
              if media_lib.is_fin_noise(a.get("title", ""), a.get("summary", "")):
                skipped["财经水文"] += 1
                continue
              # 其它平台：仅当"太离谱"才抓
              if cfg.get_int("FETCH_OTHERS_IF_SEVERE", 1) != 1:
                skipped["其它平台不抓"] += 1
                continue
              if not (judge.is_severe(a["title"] + " " + a.get("summary", ""))
                      or media_lib.is_report_tier(a.get("author", ""))):
                # 2026-09-17 用户口径（只放宽闸门）：非核心平台上「品牌词 + 负面词」也放行
                if not others_brand_neg(a):
                    skipped["其它平台不抓"] += 1
                    continue
                relaxed.append(a)
        if tk:
            seen_titles.add(tk)
        seen_urls.add(url)
        out.append(a)
    # 核心平台优先：否则搜狐/百家号的基金通稿水文会把单轮额度全挤占
    out.sort(key=lambda x: 0 if registry.is_core_host(x["url"]) else 1)
    log.info("%s 候选 %s 篇 | 跳过 %s", brand, len(out), skipped)
    if relaxed:
        log.info("其它平台「品牌词」放宽放行 %s 篇：%s", len(relaxed),
                 "；".join((x.get("title") or "")[:34] for x in relaxed[:6]))
    if relaxed_neu:
        log.info("其它平台中性池重判为负面放行 %s 篇：%s", len(relaxed_neu),
                 "；".join((x.get("title") or "")[:34] for x in relaxed_neu[:6]))
    return out


def run_observation(hosts):
    expired = store.obs_expire_old(cfg.get_float("OBSERVE_LIFETIME_HOURS", 24))
    if expired:
        log.info("待观察队列过期清退 %s 条（超 %s 小时）", expired, cfg.get_float("OBSERVE_LIFETIME_HOURS", 24))
    subs = [d for h in (hosts or []) for d in (HOST_GROUPS.get(h) or [])]
    due = store.obs_due(cfg.get_float("OBSERVE_RECHECK_HOURS", 4), limit=20,
                        url_contains=subs or None)
    if hosts and not subs:          # 主线（others）：不碰核心平台的条目，避免跟支线重复开浏览器
        due = [x for x in due if not registry.is_core_host(x["url"])]
    if not due:
        return
    log.info("复查到期条目 %s 条", len(due))
    for it in due:
        if lock.higher_running(LOCK) or lock.ondemand_running():
            break
        res = registry.fetch(it["url"], it["title"])
        if res.get("blocked"):
            browser.note_blocked(f"复查 {it['url'][:60]}", key=LOCK)
            break
        if too_old(res.get("ts"), "POST_MAX_AGE_DAYS", 7):
            log.info("复查条目已过旧（%.0f 天）→ 退队: %s", base.age_days(res.get("ts")), it["url"][:60])
            store.obs_update(it["url"], "expired")
            continue
        neg = judge.classify_negative(it, res.get("comments") or [],
                                        brand=it.get("brand") or cfg.get("TARGET_KEYWORD", "")) if res.get("comments") else []
        neg = fresh_negatives(neg, res.get("comments") or [])
        if neg and (brand_relevant(it, res) and push_age_ok(res)):
            log.info("复查升级：%s", it["url"][:70])
            try:
                article = {"title": it["title"], "url": it["url"],
                           "raw_url": it["url"], "author": it["author"],
                           "platform": it["platform"], "summary": ""}
                text = judge.build_report_text(article, res, res["comments"], neg)
                img = evidence.make_evidence(it["url"],
                                             [res["comments"][i]["content"] for i in neg],
                                             OUT_DIR / f"evidence_{abs(hash(it['url'])) % 10**10}.jpg")
                if not DRY:
                    push.push_report(text, img)
                    log.info("推送正文：\n%s", text)      # 落日志便于事后审计（2026-09-17）
                    store.mark_pushed(it["url"], it["title"], res.get("platform", ""))
                store.obs_update(it["url"], "upgraded")
            except Exception as e:
                log.warning("复查推送失败: %s", e)
        else:
            store.obs_update(it["url"], "pending")
        time.sleep(random.uniform(*GAP))


def main():
    global LOCK, DRY
    ap = argparse.ArgumentParser()
    ap.add_argument("--hosts", default="all",
                    help="平台组：douyin / kuaishou / weibo / others / all（可逗号多选）")
    ap.add_argument("--lock", default="stream",
                    help="互斥锁名：stream(主线) / douyin / kuaishou / weibo / xhs")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--gap", default=None, help="MIN,MAX")
    ap.add_argument("--brand", default="星核科技")
    ap.add_argument("--scheme", default=None)
    ap.add_argument("--jitter", type=int, default=0, help="开跑前随机延迟(分钟)")
    ap.add_argument("--search", action="store_true",
                    help="微博站内搜索当候选（不走云舆）；搜索不可用则回退云舆")
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args()

    LOCK = args.lock
    DRY = args.dry
    # 正文风险：①主线(stream) ③微博(weibo) ②抖音(douyin) =「正文+评论」
    #   （2026-09-24 用户：「严格按总纲表」①主线 ③微博；**2026-10-12 用户：「全部都要…
    #   只要负面都通报」→ 抖音也纳入正文风险**）→ 评论没判出负面时再看正文本身。
    body_risk_on = LOCK in ("stream", "weibo", "douyin")
    push.set_brand(args.brand)      # 告警只发本线品牌的群（别串到知源/小红书群）
    add_line_log(LOCK)          # 每条线单独一份日志，便于区分主线/微博线
    hosts = [] if args.hosts in ("all", "") else [h.strip() for h in args.hosts.split(",") if h.strip()]
    if args.gap:
        a, b = args.gap.split(",")
        gap = (float(a), float(b))
    else:
        gap = (cfg.get_float("GAP_MIN", 4), cfg.get_float("GAP_MAX", 9))
    global GAP
    GAP = gap
    limit = args.limit or cfg.get_int("ROUND_LIMIT", 15)

    if args.jitter > 0:
        d = random.uniform(0, args.jitter * 60)
        log.info("抖动 %.0f 秒后开始…", d)
        time.sleep(d)

    lock.cleanup_stale()
    # 2026-10-27 用户口径：「碰到定时线时，以主动线为先，跑完再接着跑定时线」
    #   → 主动线（企微机器人按需跑一次）在跑时，这里**等**，不是跳过本轮。
    lock.wait_ondemand(timeout=cfg.get_float("SCHED_WAIT_ONDEMAND_MIN", 30) * 60, tag=LOCK)
    if lock.higher_running(LOCK):
        log.info("检测到更高优先级任务在跑（%s），本轮不启动", lock.higher_running(LOCK))
        return
    if not lock.claim(LOCK):
        log.info("%s 已有实例在跑，退出", LOCK)
        return
    log.info("已占位 %s (pid=%s)", LOCK, __import__("os").getpid())
    _others = lock.other_running(LOCK)
    if _others:     # 抢占方（微博/小红书）等主线在条目边界让位，别白丢一整轮
        log.info("等待其它线释放浏览器占用（%s）…", _others)
        lock.wait_others_clear(LOCK, timeout=cfg.get_float("WAIT_OTHERS_SECONDS", 120))

    try:
        scheme = args.scheme or (cfg.get("ZHIPU_SCHEME_ID") if args.brand == cfg.get("ZHIPU_TARGET_KEYWORD")
                                 else cfg.get("YUQING_SCHEME_ID"))
        cands = None
        if args.search:
            cands = fetch_search_candidates(cfg.get("TARGET_KEYWORD", "星核科技"), hosts)
            if cands is None:
                log.warning("微博站内搜索不可用（风控/打不开）→ 回退云舆候选")
        if cands is None:
            cands = fetch_candidates(scheme, args.brand, hosts)
        if not cands:
            log.info("无新候选，跳过（不开浏览器）")
            run_observation(hosts)
            return

        done = 0
        for a in cands:
            if done >= limit:
                break
            if lock.higher_running(LOCK):
                log.info("更高优先级任务到点 → 本轮让位退出（已处理 %s 条）", done)
                break
            # 2026-10-27：主动线优先 —— 条目边界让位，主动线跑完自动续跑
            if lock.yield_to_ondemand(LOCK, sys.argv, done):
                break
            if browser.streak() and browser.circuit_open():
                log.warning("连续命中风控 %s 次 → 熔断本轮", browser.streak())
                break
            browser.wait_cooldown()

            url = a["url"]
            try:
                res = registry.fetch(url, a.get("platform", ""), a.get("title", ""))
            except Exception as e:
                log.warning("抓取异常 %s: %s", url[:70], e)
                store.mark_seen(url, a.get("platform"), a.get("title"))
                continue
            done += 1
            store.mark_seen(url, a.get("platform"), a.get("title"))

            # 标题来源（2026-10-14 用户：「碰到视频链接，标题以视频真实文案为准」）：
            #   ① 视频帖（抖音/快手）：一律改用平台抓到的真实文案（云舆标题可能跟它给的链接
            #      不是同一条视频——实测一条标题写星核科技、链接却是别人的 5090 视频）；
            #   ② 微博站内搜索/其它无标题：拿帖文当标题/摘要。
            _txt = (res.get("text") or "").strip()
            _is_video = res.get("platform") in ("抖音", "快手") or \
                bool(re.search(r"(douyin\.com|iesdouyin\.com|kuaishou\.com)", url))
            if res.get("ok") and _txt and (_is_video or not (a.get("title") or "").strip()):
                _old = (a.get("title") or "").strip()
                if _is_video and _old and _old[:20] != _txt[:20]:
                    log.info("标题改用平台真实文案：云舆「%s」→「%s」", _old[:20], _txt[:20].replace("\n", " "))
                a["title"] = _txt[:60].replace("\n", " ")
                a["summary"] = _txt[:200]

            if res.get("blocked"):
                browser.note_blocked(f"{res.get('platform')} {url[:60]}", key=LOCK)
                continue
            if not res.get("ok"):
                log.info("无数据: [%s] %s", res.get("platform"), (a.get("title") or "")[:30])
                continue

            if too_old(res.get("ts"), "POST_MAX_AGE_DAYS", 7):
                log.info("内容过旧（%.0f 天前发布）→ 不推: [%s] %s",
                         base.age_days(res.get("ts")), res.get("platform"), (a.get("title") or "")[:30])
                continue

            comments = res.get("comments") or []
            if not brand_relevant(a, res):
                log.info("与品牌无关（未出现 %s 类关键词）→ 不推: [%s] %s",
                         "/".join(cfg.get_list("BRAND_RELEVANCE_KEYWORDS")),
                         res.get("platform"), (a.get("title") or "")[:28])
                continue
            neg_idx = judge.classify_negative(a, comments, brand=args.brand) if comments else []
            neg_idx = [i for i in neg_idx if i < len(comments)]
            neg_idx = fresh_negatives(neg_idx, comments)      # 只留近 COMMENT_MAX_AGE_DAYS 天
            kind = judge.decide(a, res, len(neg_idx))
            # 正文风险（2026-09-24 用户：「严格按总纲表」，①主线 ③微博 =「正文+评论」）：
            #   评论没判出负面 → 再看【正文本身】是否主观负面 → 单独推一条【正文风险】。
            #   正文取「平台帖文（res.text）」，拿不到就退回云舆标题+摘要。
            body_why, body_txt = "", ""
            if body_risk_on and not neg_idx:
                body_txt = (res.get("text") or "").strip() or (a.get("summary") or "").strip()
                if len(body_txt) >= 8 and push_age_ok(res):
                    try:
                        body_why = judge.text_subjective_negative_detail(
                            a, body_txt, comments,
                            sensitivity=judge.sensitivity_of(args.brand)) or ""
                    except Exception as e:
                        log.warning("正文风险判定失败: %s", e)
            log.info("[%s] %s | 互动=%s 评论=%s 负面=%s 正文风险=%s → %s", res.get("platform"),
                     (a.get("title") or "")[:28], res.get("interaction"), len(comments),
                     len(neg_idx), body_why or "-", kind)

            if body_why:
                text = judge.build_report_text(a, res, [], brand=args.brand,
                                               body_risk_reason=body_why)
                try:
                    frag = max([x for x in re.split(r"\s+", body_txt) if len(x) >= 8], key=len)
                except ValueError:
                    frag = body_txt[:40]
                img = None
                try:
                    img = evidence.make_evidence(url, [frag] if frag else [],
                                                 OUT_DIR / f"evidence_body_{abs(hash(url)) % 10**10}.jpg")
                except Exception as e:
                    log.warning("正文证据图失败: %s", e)
                if DRY:
                    log.info("[DRY] 将推送（正文风险）：\n%s\n（图：%s）", text, img)
                elif push.push_report(text, img):
                    store.mark_pushed(url, a.get("title"), res.get("platform", ""))
                    log.info("✅ 已推送（正文风险）%s", (a.get("title") or "")[:30])
                    log.info("推送正文：\n%s", text)
            elif kind == judge.REPORT and not neg_idx and not body_why:
                # 2026-10-27 用户口径「全部平台去掉数据门槛，只要是判定为负面就报」：
                #   云舆/本地已判为负面，但评论没抓到负面、正文也没判出主观负面（含 0 互动 0 评论）→
                #   以前会压成「待观察」不推，现在**照样通报**，并在【正文风险】行写清判定来源。
                if not push_age_ok(res):
                    continue
                reason = "云舆/本地判定为负面（评论与互动数据不足，未见具体负面评论）"
                text = judge.build_report_text(a, res, [], brand=args.brand,
                                               body_risk_reason=reason)
                img = None
                try:
                    frag = (a.get("summary") or a.get("title") or "")[:60]
                    img = evidence.make_evidence(url, [frag] if frag else [],
                                                 OUT_DIR / f"evidence_low_{abs(hash(url)) % 10**10}.jpg")
                except Exception as e:
                    log.warning("低互动负面证据图失败: %s", e)
                if DRY:
                    log.info("[DRY] 将推送（低互动负面）：\n%s\n（图：%s）", text, img)
                elif push.push_report(text, img):
                    store.mark_pushed(url, a.get("title"), res.get("platform", ""))
                    log.info("✅ 已推送（低互动负面）%s", (a.get("title") or "")[:30])
                    log.info("推送正文：\n%s", text)
            elif kind == judge.OBSERVE:
                store.obs_add(url, args.brand, a.get("author", ""), a.get("title", ""),
                              res.get("platform", ""),
                              "中性(本地判负)" if a.get("_local_neg") else a.get("sentiment", ""),
                              media_lib.tier_of(a.get("author", "")) or "")
            elif kind == judge.REPORT and neg_idx:
                if not push_age_ok(res):
                    continue
                text = judge.build_report_text(a, res, comments, neg_idx)
                img = None
                try:
                    img = evidence.make_evidence(url, [comments[i]["content"] for i in neg_idx],
                                                 OUT_DIR / f"evidence_{abs(hash(url)) % 10**10}.jpg")
                except Exception as e:
                    log.warning("证据图失败: %s", e)
                if DRY:
                    log.info("[DRY] 将推送：\n%s\n（图：%s）", text, img)
                else:
                    if push.push_report(text, img):
                        store.mark_pushed(url, a.get("title"), res.get("platform", ""))
                        log.info("✅ 已推送 %s", a["title"][:30])
                        log.info("推送正文：\n%s", text)      # 落日志（2026-09-17）
            time.sleep(random.uniform(*gap))

        run_observation(hosts)
    finally:
        try:
            if not browser.streak():
                push.clear_block(LOCK)      # 本轮没命中风控 → 连续计数归零（2026-09-20）
        except Exception:
            pass
        browser.close_browser()
        lock.release(LOCK)
        log.info("本轮结束")


LOCK = "stream"
DRY = False
GAP = (4.0, 9.0)

if __name__ == "__main__":
    main()
