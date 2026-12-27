# -*- coding: utf-8 -*-
"""微信线（公众号 + 视频号）采集入口 —— 2026-09-17 新建

用户口径（2026-09-17 15:41）：「公众号和视频号的搜索关键词还有遍历的规则跟小红书一样」。
落地为：
    同一批关键词（默认 = 小红书的：知源=知源,ZGen,知源 方启明 / 星核科技=星核科技）
    → 微信「搜一搜」结果页**从上到下取前 N 条**（微信搜一搜没有「综合/最新」排序，
      混排 feed 的「从上到下」即等价于小红的「综合」）
    → 1 天时间窗 → 看过的也重看 → **只推【新增】负面** → 同一条 24h 最多通报 1 次
    → 走企微（知源群 / 星核科技群按品牌路由）

实测数据结构与解析见 `collectors/wechat.py` 顶部说明。

用法：
    python run_wechat.py [--brand 知源|星核科技] [--kw 词] [--scrolls 3] [--limit 15]
                         [--kind all|article|video] [--dry] [--reset-seen]

2026-09-18 用户要求「微信的公众号和视频号也切换成定时任务」→ 拆成两条独立定时任务：
    · 微信公众号 → `python run_wechat.py --kind article`（奇数小时 :05）
    · 微信视频号 → `python run_wechat.py --kind video`（偶数小时 :50）
`--kind` 在**解析卡片后、过闸之前**就按载体过滤，所以两条线的 `wx_seen.json`
不会互相吃掉对方的卡；两条线共用一把单实例锁（`data/.wx_running`），撞上时后到的那条本轮跳过。

2026-09-19 用户要求「微信的知源线和微信的星核线分开」→ 上面两条再按**品牌**各拆一条（共 4 条，
每条都带 `--brand`），且知源线的通报改发**微信专用群**（`WX_ZHIPU_WECOM_WEBHOOK_URL`，
key=your-webhook-key…）：
    · 微信·公众号·知源   `--kind article --brand 知源`（奇数小时 :05）
    · 微信·公众号·星核科技 `--kind article --brand 星核科技`（奇数小时 :35）
    · 微信·视频号·知源   `--kind video   --brand 知源`（偶数小时 :50）
    · 微信·视频号·星核科技 `--kind video   --brand 星核科技`（偶数小时 :20）
**只在微信线生效**：其它知源线（小红书）仍发 `ZHIPU_WECOM_WEBHOOK_URL` 那个群。
"""
import argparse
import io
import json
import logging
import re
import sys
import time
from pathlib import Path

SRC = Path(__file__).resolve().parent
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import config as cfg
import judge
import lock
import push
import store
from collectors import wechat
from collectors.xhs import brand_keywords as xhs_keywords, relevance_keywords as xhs_relevance
from paths import DATA_DIR, LOGS_DIR, OUT_DIR

log = logging.getLogger(__name__)


class _YieldToOndemand(Exception):
    """主动线（群 @ 贴链接）抢占：定时线在条目边界优雅退出本轮，跑完自动续跑。"""


SEARCH_KW = "搜一搜"
SEEN_F = DATA_DIR / "wx_seen.json"
LOCK_F = DATA_DIR / ".wx_running"
VIDEO_TAB_F = DATA_DIR / "wx_video_tab.json"      # 关键词 → 子栏条里第几个是「视频」
ARTICLE_TAB_F = DATA_DIR / "wx_article_tab.json"  # 关键词 → 子栏条里第几个是「文章」（2026-09-30）
BRANDS = ("星核科技", "知源")
KW_DEFAULT = {
    "知源": "知源,ZGen,知源 方启明",
    "星核科技": "星核科技,沈国栋",
}


def setup_log():
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
    sh = logging.StreamHandler(io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True))
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    fh = logging.FileHandler(LOGS_DIR / "run_wechat.log", encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)


# ── 配置 / 词表 ────────────────────────────────────────────────
def wx_keywords(brand: str) -> list:
    """品牌 → 关键词列表（首个=主词）。**只按逗号切**（词内可带空格，如「知源 方启明」）。"""
    key = "WX_KEYWORDS_ZHIPU" if brand == "知源" else "WX_KEYWORDS_MORE"
    raw = (cfg.get(key, "") or "").strip() or KW_DEFAULT.get(brand, brand)
    return [x.strip() for x in re.split(r"[,，]+", raw) if x.strip()]


def relevance(brand: str) -> list:
    """相关性闸门词组：与小红书同源（可分别配 ZHIPU_ / BRAND_ 两组）。"""
    try:
        return xhs_relevance(brand)
    except Exception:
        return wx_keywords(brand)


# ── 单实例锁（微信线不用浏览器，所以**不参与** lock.py 那套 Edge profile 互斥）──
def _wx_pid_alive(pid: int) -> bool:
    """锁里记的 pid 是否真活着（2026-10-26 新增）。"""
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
                return True
            return code.value == 259        # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    except Exception:
        return True


def wx_lock(timeout_min: float = 120) -> bool:
    """微信线单实例锁。

    ⚠ 2026-10-26 修复：原来**只看时间不看进程死活** —— 只要锁文件里的 ts 在 2 小时内
    就一律拒绝启动，哪怕记录的那个进程早就没了（被 kill / 崩溃 / 沙箱回收）。
    后果：任何一轮中断都把后续**2 小时**的四条微信线全部挡在门外，日志只留一句
    「已有微信采集在跑，本轮不重复启动」，看起来像"没在跑"，实际是锁僵尸。
    现在：时间窗内还要求 pid 真活着；pid 已死 → 直接接管这把锁。
    """
    now = time.time()
    try:
        if LOCK_F.exists():
            info = json.loads(LOCK_F.read_text(encoding="utf-8"))
            ts = float(info.get("ts") or 0)
            pid = int(info.get("pid") or 0)
            if now - ts < timeout_min * 60:
                if _wx_pid_alive(pid):
                    return False
                log.warning("发现僵尸锁（pid=%s 已不在）→ 接管本轮", pid)
    except Exception:
        pass
    import os as _os
    LOCK_F.write_text(json.dumps({"pid": _os.getpid(), "ts": now}), encoding="utf-8")
    return True


def wx_unlock():
    try:
        LOCK_F.unlink()
    except Exception:
        pass


# ── 去过重名单 ────────────────────────────────────────────────
def load_seen() -> dict:
    if SEEN_F.exists():
        try:
            return json.loads(SEEN_F.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_seen(d: dict):
    try:
        seen = sorted(d.items(), key=lambda kv: kv[1].get("ts") or 0, reverse=True)[:3000]
        SEEN_F.write_text(json.dumps(dict(seen), ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as e:
        log.warning("写 wx_seen.json 失败: %s", e)


def load_video_tab_cache() -> dict:
    try:
        import json
        if VIDEO_TAB_F.exists():
            return json.loads(VIDEO_TAB_F.read_text(encoding="utf-8")) or {}
    except Exception as e:
        log.debug("读视频栏缓存失败: %s", e)
    return {}


def load_article_tab_cache() -> dict:
    try:
        import json
        if ARTICLE_TAB_F.exists():
            return json.loads(ARTICLE_TAB_F.read_text(encoding="utf-8")) or {}
    except Exception as e:
        log.debug("读文章栏缓存失败: %s", e)
    return {}


# ── 负面判定（一次 LLM 调用判一批卡）────────────────────────────


def comment_fresh(c, days: float) -> bool:
    """留言是否落在允许时间内（2026-09-18 用户：「超过三天的就不需要报了」）。

    时间未知（ts=0）→**留下**（不因时间丢掉，宁可多看一眼）；超过 days 天 → 丢掉。
    """
    ts = float(c.get("ts") or 0)
    if not ts:
        return True
    return ts >= time.time() - days * 86400


def wx_body_risk_on(brand: str) -> bool:
    """微信线「正文风险」开关（**按品牌分开**）。

    2026-09-24 用户：「严格按总纲表」——⑥微信·公众号 =「正文+评论」：
    星核公众号用 `WX_TEXT_RISK_REPORT_MORE`，知源公众号用 `WX_TEXT_RISK_REPORT`。
    2026-10-12 用户：「微信知源本来就是要通报正文负面的呀！」→ 知源公众号置 1
    （2026-09-23 曾一度错关为 0）。
    2026-10-12 用户：「全部都要…只要负面都通报」→ 视频号也判正文
    （`WX_VIDEO_TEXT_RISK=1`，四个视频号线都判；2026-09-23 曾关为 0）。
    """
    if brand == "知源":
        return cfg.get_int("WX_TEXT_RISK_REPORT", 0) == 1
    return cfg.get_int("WX_TEXT_RISK_REPORT_MORE", 0) == 1


def find_hits(pool, brand: str, body_risk: bool = False):
    """返回 {下标: 风险点}；LLM 失败/异常返回 None（本轮不推）。

    2026-09-19 用户口径：「微信不要拿视频卡了，点进去后打开评论，**筛选逻辑跟小红的
    评论筛选逻辑一样**。公众号和视频号都是，**看评论为主**；文章如果是中性或者是正常
    财经新闻就不用推送。」
    **2026-09-23 用户：「知源的小红书和微信恢复之前那样，正文和评论都抓」**
    → 知源恢复「正文也算」（`body_risk=True`，口径同 §7.1.3）：
      评论有负面 → 评论通报；评论无负面、但**正文主观负面** → 正文风险通报
      （`c["body_risk"]=1`，走 `build_report_text_zhipu_risk`）。
      2026-09-24 用户：「严格按总纲表」→ ④小红书 ⑥公众号 =「正文+评论」：
      评论有负面 → 评论通报；评论无负面、但正文主观负面 → 正文风险通报。
      星核科技以 `WX_TEXT_RISK_REPORT_MORE` 开（**仅公众号文章**；视频号只看评论）。
    """
    hits = {}
    for i, c in enumerate(pool):
        cms = [x for x in (c.get("comments") or []) if x.get("text")]
        neg = []
        if c.get("cmt_judged"):
            neg = [x for x in (c.get("neg_comments") or []) if x.get("text")]
            if neg:
                c["neg_comments"] = neg
                hits[i] = "评论：" + re.sub(r"\s+", " ", neg[0]["text"])[:26]
                log.info("  [评论负面 %s 条·采集时已判] %s → %s", len(neg),
                         c["title"][:22], hits[i])
            else:
                log.info("  [评论区无负面] %s（%s 条留言）", c["title"][:26], len(cms))
        elif not cms:
            log.info("  [没读到评论] %s", c["title"][:26])
        else:
            items = [{"user": x.get("user", ""), "content": x.get("text", ""),
                      "time_text": x.get("time_text", "")} for x in cms]
            try:
                idx = judge.classify_negative({"title": c.get("title", "")}, items, brand=brand)
            except Exception as e:
                log.warning("  评论负面判定失败: %s", e)
                idx = []
            for k in idx or []:
                if 0 <= k < len(items):
                    t = items[k]
                    neg.append({"user": t["user"], "text": t["content"],
                                "content": t["content"], "time_text": t["time_text"]})
            if neg:
                c["neg_comments"] = neg
                hits[i] = "评论：" + re.sub(r"\s+", " ", neg[0]["text"])[:26]
                log.info("  [评论负面 %s 条] %s → %s", len(neg), c["title"][:22], hits[i])
            else:
                log.info("  [评论区无负面] %s（%s 条留言）", c["title"][:26], len(items))
        if neg:
            continue
        # 正文兜底（2026-09-24 用户：「严格按总纲表」）：④小红书 ⑥公众号 = 正文+评论。
        #   知源：评论无负面 → 再判正文；星核科技：**仅公众号文章**（视频号只看评论，
        #   总纲 §2 表 ⑦ =「评论」）。
        _allow_body = bool(body_risk) and (brand == "知源" or c.get("kind") == "article")
        if _allow_body:
            rt = str(c.get("body_risk_text") or "")
            if not rt:
                desc = (c.get("desc") or "").strip()
                if desc:
                    try:
                        if judge.text_is_subjective_negative(
                                {"title": c.get("title", "")}, desc, cms):
                            rt = re.sub(r"\s+", " ", desc)[:40]
                            c["body_risk_text"] = rt
                    except Exception as e:
                        log.warning("  正文风险判定失败: %s", e)
            if rt:
                c["body_risk"] = 1
                hits[i] = "正文：" + rt
                log.info("  [正文主观负面·评论无负面] %s → %s", c["title"][:22], hits[i])
    # 兜底：判了但一条负面都没有的，返回空 dict（= 不推）
    return hits


# ── 通报文本 ──────────────────────────────────────────────────
def note_of(card) -> str:
    """给通报文本的【说明】字段（只有真拿不到时间时才写）。"""
    return "" if card.get("ts") else "列表级采集（微信搜一搜），该卡未读到发布时间"


def build_text(card, brand: str, seq: int, risk: str, replies=None, note: str = "") -> str:
    plat = card.get("载体", "微信")
    meta = []
    if card.get("duration"):
        meta.append(f"时长{card['duration']}")
    if card.get("play"):
        meta.append(f"播放{card['play']}")
    inter = " ".join(meta) or "-"
    act = (cfg.get("WX_ACTION_LINE", "") or "").strip() or \
        "微信内搜索首屏位置靠前，安排{reply_count}条评论引导（评论区需人工在微信内互动）"
    reps = [str(x).strip() for x in (replies or []) if str(x).strip()]
    try:
        act = act.format(reply_count=len(reps) or 2)
    except (KeyError, IndexError, ValueError):
        pass
    body = (card.get("desc") or card.get("title") or "").strip()
    link = (card.get("url") or "").strip()
    link_line = link or f"微信搜一搜「{card.get('keyword', '')}」（未取到独立链接）"
    cmts = [x for x in (card.get("neg_comments") or card.get("comments") or []) if x.get("text")]
    cblock = ""
    if cmts:
        cblock = "\n【评论】\n" + "\n".join(
            f"{i}. {x.get('user') or '网友'}（{x.get('time_text') or '时间未知'}）：{x['text'][:80]}"
            for i, x in enumerate(cmts[:6], 1))
    block = ""
    if reps:
        block = "\n【评论文案】\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(reps, 1))
    return (
        f"{time.strftime('%m%d')}微信舆情-{int(seq)}\n"
        f"【标题】{judge.short_title(card.get('title', ''))}\n"
        f"【载体】{plat}" + (f"（{card['author']}）" if card.get("author") else "") + "\n"
        f"【链接】{link_line}\n"
        + (f"【说明】{note}\n" if (note or "").strip() else "")
        + f"【发布时间】{card.get('time_text') or '未知'}\n"
        f"【互动】{inter}\n"
        f"【敏感内容】{risk}\n"
        f"【原帖内容】{body[:160]}"
        f"{cblock}\n"
        f"【安排举措】{act}"
        f"{block}"
    )


def _link_fallback(card) -> str:
    """【链接】取不到真实地址时的兜底文案（2026-09-28 用户：「微信有好几次推送没有地址」）。

    以前知源模板/正文风险模板取不到链接就留空，推送里那行【链接】是空的；现在统一补一句
    「微信搜一搜「词」（未取到独立链接）」，至少让看的人知道去哪找。
    """
    kw = (card.get("keyword") or "").strip()
    return f"微信搜一搜「{kw}」（未取到独立链接）" if kw else "（未取到独立链接）"


def build_text_zhipu(card, seq: int, note: str = "", replies=None) -> str:
    """微信线·知源通报：**与小红书同用一套知源模板**（§7.1.1，2026-09-23 用户要求）。

    首行 `MMDD（微信）评论舆情-N`（N ＝ 微信线自己的今日序号）；六字段同小红书：
    标题 / 链接 / 发布作者 / 评论总量 / FM总量 / 安排举措（+ 评论文案）。
    """
    neg = [x for x in (card.get("neg_comments") or []) if x.get("text")]
    comments = [{"content": x.get("text", ""), "user": x.get("user", "")} for x in neg]
    neg_idx = list(range(len(comments)))
    art = {"title": card.get("title", ""), "summary": card.get("desc", ""),
           "author": card.get("author", ""), "platform": card.get("载体", ""),
           "url": card.get("url") or "", "raw_url": card.get("url") or ""}
    total = card.get("comment_total") or len(card.get("comments") or [])
    res = {"interaction": {"评论": total}, "platform": card.get("载体", "")}
    return judge.build_report_text_zhipu(art, res, comments, neg_idx, seq=seq,
                                         replies=replies, note=note, channel="微信",
                                         link_fallback=_link_fallback(card))


def render_push_text(card, brand: str, seq: int, risk: str, replies=None, note: str = "") -> str:
    """按品牌选模板：知源 → 知源模板（同小红书）；星核科技 → 原微信模板。"""
    if brand == "知源":
        return build_text_zhipu(card, seq, note=note, replies=replies)
    return build_text(card, brand, seq, risk, replies=replies, note=note)


def build_body_risk_text(card, brand: str, art: dict, res_: dict, seq: int, risk: str) -> str:
    """【正文风险】通报（2026-09-24 用户：「严格按总纲表」，④小红书 ⑥公众号 = 正文+评论）。

    按品牌选模板：知源 → 知源模板（同小红书，含序号）；星核科技 → 通用模板 + 【正文风险】行。
    """
    reason = risk[3:] if risk.startswith("正文：") else risk
    if brand == "知源":
        return judge.build_report_text_zhipu_risk(art, res_, seq=seq,
                                                  desc=(card.get("desc") or ""),
                                                  reason=reason, channel="微信",
                                                  link_fallback=_link_fallback(card))
    return judge.build_report_text(art, res_, [], brand=brand, body_risk_reason=reason,
                                   link_fallback=_link_fallback(card))


def make_replies(card, brand: str) -> list:
    """自助评论文案：知源走 zhipu_replies，星核科技走 build_with_llm。

    2026-09-29 用户「全部FM+5」：星核线也按 `judge.reply_count(负面数)` 出条数（原来固定 5 条），
    且把本条真实负面评论传进去（以前传的是空列表 → 只能出 5 条）。
    """
    art = {"title": card.get("title", ""), "summary": card.get("desc", ""),
           "author": card.get("author", ""), "platform": card.get("载体", ""),
           "url": card.get("url") or "", "raw_url": card.get("url") or ""}
    neg = [{"user": x.get("user", ""), "content": x.get("text", "")}
           for x in (card.get("neg_comments") or []) if x.get("text")]
    if brand == "知源":
        if not neg:                     # 没读到留言/判无负面时，用现有留言当上下文，但没有负面时少写
            neg = [{"user": x.get("user", ""), "content": x.get("text", "")}
                   for x in (card.get("comments") or [])[:2]]
        try:
            return judge.zhipu_replies(art, {"platform": card.get("载体", "")}, neg)
        except Exception as e:
            log.warning("生成评论文案失败: %s", e)
            return []
    try:
        out = judge.build_with_llm(art, {"platform": card.get("载体", ""), "interaction": {}},
                                   neg, brand=brand)
        n = judge.reply_count(len(neg))
        return [str(x).strip() for x in (out.get("评论文案") or []) if str(x).strip()][:n]
    except Exception as e:
        log.warning("生成评论文案失败: %s", e)
        return []


# ── 采集 ──────────────────────────────────────────────────────
def ensure_search_page(win, doc, kw):
    """确保页面停在「{kw} - 搜一搜」。失败时点左侧导航重置搜一搜再试。

    返回 (ok, doc)——doc 可能被重置换掉，调用方必须用返回的这个。
    """
    # 子页（如「{kw} - 视频 - 搜一搜」）里**没有后退按钮**（2026-09-18 实测），
    # 直接走左侧导航重置，省掉一轮 20s 的搜索超时
    if wechat._in_sub_tab(wechat.page_title(doc) or ""):
        log.info("  当前在子页「%s」→ 先左侧导航重置", wechat.page_title(doc)[:28])
        nd = wechat.nav_reset(win, keyword=kw)
        if nd is not None:
            doc = nd
        wechat.activate(win)
        time.sleep(1.0)
    if wechat.search_page(doc, kw):
        return True, doc
    for attempt in range(2):
        log.warning("  搜索「%s」失败 → 重置搜一搜页后重试（第 %s 次）", kw, attempt + 1)
        nd = wechat.nav_reset(win, keyword=kw)
        if nd is None:
            return False, doc
        doc = nd
        wechat.activate(win)
        time.sleep(1.2)
        if wechat.search_page(doc, kw):
            return True, doc
    log.warning("  重置后仍搜不出「%s」（当前：%s）", kw, wechat.page_title(doc))
    return False, doc


def collect_cards(win, doc, keywords, brand: str, scrolls: int, top_n: int,
                  days: float, tol: float, read_max: int, read_articles: bool,
                  judge_cmt=None, kinds=("video", "article"), judge_text=None):
    """跑完一组关键词 → 返回**本轮要判定的卡片**（已过相关性闸门 + 时间窗）。

    ⚠ 2026-09-17 重构：相关性闸门 / 时间窗 / 「点开文章补发布时间」全部搬进来，
    因为**必须在某个关键词的搜索结果还显示在页面上时点开它的文章卡**——
    一旦搜下一个词，前一个词的卡片控件就全部失效（实测踩过：12 篇文章只读到 2 篇，
    剩下 10 篇的控件全部指向死控件，rebind 也救不回来）。
    """
    seen_keys, out = set(), []
    rel = relevance(brand)
    read_videos = cfg.get_int("WX_READ_VIDEOS", 1) == 1 and "video" in kinds
    read_videos_max = cfg.get_int("WX_READ_VIDEOS_MAX", 6)
    vt_cache = load_video_tab_cache()          # 关键词 → 「视频」子栏是第几个（2026-09-23）
    at_cache = load_article_tab_cache()        # 关键词 → 「文章」子栏是第几个（2026-09-30）
    art_tab_on = cfg.get_int("WX_ARTICLE_TAB", 1) == 1 and "article" in kinds
    for _ki, kw in enumerate(keywords, 1):
        # 2026-10-27：主动线抢占 —— 每条关键词开始前让位（被 @ 时先停，跑完自动续跑）
        if lock.yield_to_ondemand("wx", sys.argv, _ki - 1):
            log.info("已让位给主动线，本轮先停（关键词已处理 %s 个），主动线跑完会自动续跑", _ki - 1)
            return
        log.info("· 搜一搜「%s」", kw)
        ok, doc = ensure_search_page(win, doc, kw)
        if not ok:
            log.warning("  搜索失败，跳过该词")
            continue
        # 2026-09-30：文章卡改从「文章」子栏取后，**纯文章线**不再需要先解析综合页
        #   （省 ~1 min/词）；只有带视频的线（--kind all / video）或文章栏不可用时才用综合页。
        # 2026-10-27 用户口径：「视频号在搜一搜之后**先切换视频栏再抓数据**」。
        #   → 纯视频线（--kind video）不再先解析综合页，直接进「视频」子栏；综合页只在子栏打不开时兜底。
        #   混合线（--kind all）仍先解析综合页（文章卡要用）。
        pure_video = ("video" in kinds) and ("article" not in kinds)
        need_combined = ("video" in kinds and not pure_video) or (not art_tab_on)
        got = []
        if pure_video:
            log.info("  （视频线：跳过综合页，先切「视频」子栏再抓卡）")
        if need_combined:
            wechat.wait_loaded(doc, timeout=25)
            wechat.scroll_feed(doc, times=scrolls)
            wechat.wait_loaded(doc, timeout=20, min_h=2500)
            got = wechat.parse_feed(doc, brand)
            log.info("  解析到 %s 张卡（%s）", len(got),
                     {k: sum(1 for c in got if c["kind"] == k) for k in
                      ("video", "article", "account", "stock", "underline", "qa", "baike", "site")})
        else:
            log.info("  （文章线：跳过综合页解析，直接进「文章」子栏）")
        # ①b 【已废弃（2026-09-19）】原来从「搜一搜 → 视频」子栏取视频卡；
        #   用户「不用点击视频号这一栏，直接搜一搜搜索关键词后，可以看到视频」
        #   → 视频卡直接从**综合页**拿，不再进子栏。
        # ①b 视频卡：从**综合页**拿作兜底（真正靠得住的来源是「视频」子栏，见 ③b）；
        #   2026-09-30 用户：「公众号的搜索……'文章'栏下面有最新和最热，照旧看前 15 张卡。
        #   视频号的逻辑也一样，切换到视频栏看最新和最热」→
        #   文章卡改从「文章」子栏取（最新/最热 各前 top_n 张），视频卡仍从「视频」子栏取。
        n, n_zh = 0, 0
        cards = []
        for c in got:
            if c["kind"] != "video" or "video" not in kinds:
                continue          # 视频卡：综合页兜底；文章卡走下面的「文章」子栏
            if n_zh >= top_n:
                continue
            n_zh += 1
            n += 1
            k = wechat.card_key(c)
            if k in seen_keys:
                continue
            seen_keys.add(k)
            c["key"] = k
            c["keyword"] = kw
            c["brand"] = brand
            c["载体"] = "微信视频号"
            c["ts"] = wechat.card_ts(c)
            cards.append(c)

        # ①c 文章卡：进「文章」子栏 → 最新 / 最热 各取前 top_n 张 → **就地读**
        #   2026-09-30 用户：「公众号的搜索……'文章'栏下面有最新和最热，照旧看前 15 张卡。
        #   视频号的逻辑也一样，切换到视频栏看最新和最热」→ 文章卡从「文章」子栏取。
        #   ⚠ 切换排序会让上一排序的卡片控件全部失效（虚拟列表重渲染）→ 必须「取完一个排序
        #   就趁它还开着把文章点开读完」，不能先全收完再统一读（实测踩过：30 张全重绑失败）。
        art_tab_used = False
        art_out = []
        if art_tab_on:
            ok_a, doc = wechat.open_article_tab(win, doc, kw, cache=at_cache,
                                                cache_path=ARTICLE_TAB_F)
            if ok_a:
                art_tab_used = True
                wechat.wait_loaded(doc, timeout=20)

                def _jcmt_a(card_, got_, cms_):
                    if judge_cmt is None:
                        return None
                    ts_ = float(got_.get("ts") or 0)
                    if not ts_ or ts_ < time.time() - (days * 86400 + tol * 3600):
                        return None
                    return judge_cmt(card_, got_, cms_)

                def _read_article_card(c2, tag=""):
                    """点开一篇（文章栏）文章 → 补 时间/作者/正文/留言 → 证据图/链接。"""
                    nonlocal doc
                    try:
                        got2 = wechat.open_article(win, doc, c2, judge_cmt=_jcmt_a,
                                                   judge_text=judge_text)
                    except Exception as e:
                        log.warning("  点开文章失败: %s", e)
                        return False
                    if not got2.get("ts"):
                        log.info("  点开没读到时间：%s", c2["title"][:24])
                        return False
                    c2["ts"] = got2["ts"]
                    c2["time_text"] = got2.get("time_text") or c2.get("time_text") or ""
                    if got2.get("author"):
                        c2["author"] = got2["author"]
                    if got2.get("text"):
                        c2["desc"] = got2["text"][:800]
                    c2["comments"] = got2.get("comments") or []
                    c2["comment_total"] = got2.get("comment_total") or 0
                    if got2.get("cmt_judged"):
                        c2["cmt_judged"] = True
                        c2["neg_comments"] = got2.get("neg_comments") or []
                    if got2.get("image"):
                        c2["evidence"] = got2["image"]
                    if got2.get("url"):
                        c2["url"] = got2["url"]
                    if got2.get("body_risk_text"):
                        c2["body_risk_text"] = got2["body_risk_text"]
                        if got2.get("text_evidence"):
                            c2["text_evidence"] = got2["text_evidence"]
                    log.info("  点开文章%s：%s | 发布=%s | 作者=%s | 留言=%s条(共%s)", tag,
                             c2["title"][:22], got2.get("time_text"),
                             got2.get("author") or "-", len(c2.get("comments") or []),
                             got2.get("comment_total") or "?")
                    return True

                # 支持「名称:篇数」逐排序设上限（如「最新:10,最热:6」）；不写篇数就用 READ_MAX
                default_read = cfg.get_int("WX_ARTICLE_TAB_READ_MAX", 8)
                sorts = []
                for _tok in (cfg.get("WX_ARTICLE_TAB_SORTS") or "最新,最热").split(","):
                    _tok = _tok.strip()
                    if not _tok:
                        continue
                    _nm, _sep, _cnt = _tok.partition(":")
                    _nm = _nm.strip()
                    try:
                        _n = int(_cnt.strip()) if _sep else default_read
                    except Exception:
                        _n = default_read
                    sorts.append((_nm, max(1, _n)))
                if not sorts:
                    sorts = [("最新", default_read), ("最热", default_read)]
                art_page = f"{kw} - 文章 - 搜一搜"
                for sd, per_read in sorts:
                    try:
                        if sd:
                            # 2026-10-27：读完上一个排序后 feed 已滚动，排序行可能不在树里 →
                            # 先滚回顶部再切排序（否则 click_video_sort 找不到按钮直接失败，
                            # 日志表现「切到「最热」排序失败（当前选中：未知）→ 跳过该排序」）。
                            wechat.scroll_to_top(doc)
                            time.sleep(0.6)
                        if sd and not wechat.click_video_sort(win, sd):
                            log.warning("  文章栏：切到「%s」排序失败（当前选中：%s）→ 跳过该排序",
                                        sd, wechat.video_sort_active(win) or "未知")
                            continue
                        if sd:
                            wechat.wait_loaded(doc, timeout=15)
                        wechat.scroll_feed(doc, times=cfg.get_int("WX_ARTICLE_TAB_SCROLLS", 3))
                        wechat.wait_loaded(doc, timeout=15, min_h=2000)
                        grid = wechat.parse_article_grid(doc)
                        picked, skipped = [], 0
                        for c2 in grid:
                            if len(picked) >= top_n:
                                break
                            k2 = c2.get("key")
                            if not k2 or k2 in seen_keys:
                                continue
                            blob = (c2.get("title") or "") + " " + (c2.get("desc") or "")
                            if not (kw == brand or any(t and t in blob for t in rel)):
                                skipped += 1
                                continue
                            seen_keys.add(k2)
                            c2["keyword"] = kw
                            c2["brand"] = brand
                            c2["载体"] = "微信公众号"
                            c2["sort"] = sd or "默认"
                            c2["ts"] = wechat.card_ts(c2)
                            picked.append(c2)
                        need = min(len(picked), per_read)
                        log.info("  文章栏[%s]：解析 %s 张卡 → 候选 %s 张（无关 %s），读前 %s 张",
                                 sd or "默认", len(grid), len(picked), skipped, need)
                        # 2026-10-27 用户要求：「最热栏的帖子只要时间非三天内就不需要点开了」。
                        # 卡片上读不到时间（实测只有标题碎片），只能开进去看；所以这里做「连续超窗就停」：
                        #   · 「最新」按时间倒序 → 一旦遇到超窗，后面只会更旧 → 立刻停（阈值 1）；
                        #   · 「最热」按热度排 → 用连续 N 条超窗判断（WX_HOT_STOP_AFTER_OLD，默认 2）。
                        stop_after = 1 if (sd or "") == "最新" else cfg.get_int("WX_HOT_STOP_AFTER_OLD", 2)
                        old_streak = 0
                        for c2 in picked[:need]:
                            # 2026-10-27：主动线抢占 —— 每篇文章边界让位（被 @ 时先停，跑完自动续跑）
                            if lock.yield_to_ondemand("wx", sys.argv, len(art_out)):
                                raise _YieldToOndemand()
                            if wechat.page_title(doc) != art_page:
                                log.info("  已不在文章栏（当前：%s）→ 重进", wechat.page_title(doc))
                                ok4, doc = wechat.open_article_tab(win, doc, kw, cache=at_cache,
                                                                  cache_path=ARTICLE_TAB_F)
                                if not ok4:
                                    log.warning("  重进文章栏失败，剩下文章放弃")
                                    break
                                wechat.wait_loaded(doc, timeout=20)
                                if sd and wechat.video_sort_active(win) != sd:
                                    wechat.click_video_sort(win, sd)
                            if not _read_article_card(c2, "(文章栏)"):
                                continue
                            if in_window(c2, days, tol):
                                old_streak = 0
                                art_out.append(c2)
                            else:
                                log.info("  [跳过-超出时间窗] %s（%s）", c2["title"][:24],
                                         c2.get("time_text") or "时间未知")
                                old_streak += 1
                                if old_streak >= stop_after:
                                    log.info("  「%s」连续 %s 条超出时间窗 → 停止点开（按热度/时间排序，后面命中概率低）",
                                             sd or "默认", old_streak)
                                    break
                    except Exception as e:
                        log.warning("  文章栏排序「%s」处理异常：%s", sd or "默认", e)
            else:
                log.warning("  文章栏没打开（退回综合页的文章卡）：%s", wechat.page_title(doc))
        if not art_tab_used:
            for c in got:
                if c["kind"] != "article" or "article" not in kinds:
                    continue
                if n_zh >= top_n:
                    continue
                n_zh += 1
                k = wechat.card_key(c)
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                c["key"] = k
                c["keyword"] = kw
                c["brand"] = brand
                c["载体"] = "微信公众号"
                c["ts"] = wechat.card_ts(c)
                cards.append(c)

        # ① 相关性闸门：主词（=品牌名）的搜索结果不过闸
        #   （搜一搜本身就是品牌维度的，而文章卡只有标题，「大模型第一股，业绩利好！」
        #    这种标题里根本没品牌词）；宽词 / 人名（ZGen、方启明、沈国栋）才过闸。
        keep = []
        for c in cards:
            blob = (c.get("title") or "") + " " + (c.get("desc") or "")
            if c.get("keyword") == brand or any(t and t in blob for t in rel):
                keep.append(c)
            else:
                log.info("  [跳过-与本品牌无关] %s", c["title"][:30])
        # ② 时间窗（视频号卡上有相对时间；文章卡只能点开才知道发布时间）
        fresh, no_time = [], []
        for c in keep:
            if in_window(c, days, tol):
                fresh.append(c)
            elif c["kind"] == "article" and not c.get("ts"):
                no_time.append(c)
            else:
                log.info("  [跳过-超出时间窗] %s（%s）", c["title"][:26], c.get("time_text") or "时间未知")
        log.info("  [%s] 过闸：时间窗内 %s 条 / 文章卡待补时间 %s 条", kw, len(fresh), len(no_time))

        # ③ 点开文章补「发布时间 / 作者 / 正文 / 留言」（必须在当前词的页面上立刻做）
        if no_time and read_articles:
            log.info("  点开文章补时间（最多 %s 篇）", read_max)
            still = []
            for c in no_time[:read_max]:
                # 点开前确认页面还停在同一个关键词上（点开失败/页面被带跑偏时重置重搜）
                # ⚠ 2026-09-30：文章卡现在从「文章」子栗取，所以「文章」页也算正常，不能重搜
                if wechat.page_title(doc) not in (f"{kw} - 搜一搜", f"{kw} - 文章 - 搜一搜"):
                    log.info("  页面已不在「%s」（当前：%s）→ 重搜", kw, wechat.page_title(doc))
                    ok2, doc = ensure_search_page(win, doc, kw)
                    if not ok2:
                        log.warning("  重搜失败，剩下文章放弃")
                        no_time = no_time[no_time.index(c):]
                        break
                    wechat.wait_loaded(doc, timeout=20)
                    wechat.scroll_feed(doc, times=scrolls)
                    wechat.wait_loaded(doc, timeout=15, min_h=2500)
                # 读文章时就把留言判掉（知源）；有负面 → 现场滚进视口 + 红框截图
                # ⚠ 这里只能用**刚读到的 got.ts** 做时间窗（此刻 c["ts"] 还没回写）
                def _jcmt(card_, got_, cms_):
                    if judge_cmt is None:
                        return None
                    ts_ = float(got_.get("ts") or 0)
                    if not ts_ or ts_ < time.time() - (days * 86400 + tol * 3600):
                        return None
                    return judge_cmt(card_, got_, cms_)

                got2 = wechat.open_article(win, doc, c, judge_cmt=_jcmt, judge_text=judge_text)
                if got2.get("ts"):
                    c["ts"] = got2["ts"]
                    c["time_text"] = got2.get("time_text") or c["time_text"]
                    if got2.get("author"):
                        c["author"] = got2["author"]
                    if got2.get("text"):
                        c["desc"] = got2["text"][:800]
                    c["comments"] = got2.get("comments") or []
                    c["comment_total"] = got2.get("comment_total") or 0
                    if got2.get("cmt_judged"):
                        c["cmt_judged"] = True
                        c["neg_comments"] = got2.get("neg_comments") or []
                    if got2.get("image"):
                        c["evidence"] = got2["image"]      # 文章页截图（含发布时间/留言）
                    if got2.get("url"):
                        c["url"] = got2["url"]            # 2026-09-22：复制链接拿到的文章地址
                    if got2.get("body_risk_text"):    # 2026-09-23：正文风险（仅知源，见 find_hits）
                        c["body_risk_text"] = got2["body_risk_text"]
                        if got2.get("text_evidence"):
                            c["text_evidence"] = got2["text_evidence"]
                    log.info("  点开：%s | 发布=%s | 作者=%s | 留言=%s条(共%s)", c["title"][:24],
                             got2.get("time_text"), got2.get("author") or "-",
                             len(c.get("comments") or []), got2.get("comment_total") or "?")
                else:
                    log.info("  点开没读到时间：%s", c["title"][:24])
                if in_window(c, days, tol):
                    fresh.append(c)
                else:
                    still.append(c)
                    log.info("  [跳过-超出时间窗] %s（%s）", c["title"][:24],
                             c.get("time_text") or "时间未知")
            no_time = still + no_time[read_max:]
            # 开/关详情标签会改变页面宽度 → 重解析一次，把后面要截图的卡片控件重绑
            try:
                cur = {x["key"]: x for x in wechat.parse_feed(doc, brand)}
                for c in fresh + no_time:
                    if c["key"] in cur:
                        c["ctrl"] = cur[c["key"]]["ctrl"]
                        c["rect"] = cur[c["key"]]["rect"]
            except Exception as e:
                log.debug("重绑卡片失败: %s", e)
            log.info("  点开后：时间窗内 %s 条 / 仍未知 %s 条", len(fresh), len(no_time))
        # ③b/③c 视频卡：点开 → 打开评论 → 读评论（**看评论为主**，不按卡片标题判）
        #   2026-09-19 用户：「不要拿视频卡了，点进去后打开评论，筛选逻辑跟小红的评论筛选逻辑一样」。
        #   2026-09-23 用户：「知源的视频号有漏报，视频从这里找，搜一搜里面有只把视频筛出来的功能」
        #   → 视频线**先**进「搜一搜 → 视频」子栏（一屏 20+ 张卡，比综合页的 5~8 张全得多），
        #     子栏不可用才退回综合页的视频卡。⚠ 子栏必须在**没开任何视频面板**时进：
        #     面板占住右侧会改子栏条布局（2026-09-23 实测点错过栏）。
        def _read_video_card(c2, tag=""):
            """点开一张视频卡 → 取链接 → 读评论 → 判负面 → 证据图。返回是否真读过。"""
            nonlocal doc
            try:
                pane, okv, vlink, vtotal = wechat.open_video_detail(win, doc, c2, want_link=True)
            except Exception as e:
                log.warning("  点开视频失败: %s", e)
                return False
            if not okv:
                log.info("  视频详情没打开（跳过）：%s", c2["title"][:24])
                return False
            if vlink:
                c2["url"] = vlink
            cms = wechat.read_video_comments(pane)
            c2["comments"] = cms
            # 2026-09-24：评论总数在**点开评论之前**从操作栏读（vtotal）；点开后读不到，
            #   只能退化成「本轮渲染出来的评论条数」→ 通报里会写小很多（用户报障 7/8 条）
            c2["comment_total"] = vtotal or wechat.video_comment_total(pane) or 0
            log.info("  点开视频%s：%s | 评论=%s条(共%s)", tag, c2["title"][:24], len(cms),
                     c2.get("comment_total") or "?")
            if judge_cmt is not None:
                try:
                    negs = judge_cmt(c2, {"title": c2["title"], "text": c2.get("desc", ""),
                                          "ts": c2.get("ts")}, cms)
                except Exception as e:
                    log.warning("  视频评论判负面失败: %s", e)
                    negs = None
                if negs is not None:
                    c2["cmt_judged"] = True
                    c2["neg_comments"] = negs or []
                    if negs:
                        try:
                            img = wechat.shot_video_comment_evidence(
                                pane, negs,
                                OUT_DIR / f"evidence_wx_{c2['key']}_neg.jpg", win=win)
                            if img:
                                c2["evidence"] = img
                        except Exception as e:
                            log.warning("  视频评论证据图失败: %s", e)
            # 正文风险（2026-09-23 v4.0.53）：视频号没有「文章正文」，**正文 = 卡片文案/描述**；
            # ⚠ 2026-09-23 15:43 用户：「视频号不用抓正文，抓评论就行」→ 视频号**默认不做正文风险**
            #   （`WX_VIDEO_TEXT_RISK=0`，控制台可开）；公众号文章那条路径不受影响。
            # （保留原实现：开时评论没判出负面就再判一次文案，判出主观负面就趁面板还开着框出那段
            #   文字做证据图——不能等推送时补图，那时面板已关、fallback 会拍成整屏搜索结果。）
            if (cfg.get_int("WX_VIDEO_TEXT_RISK", 0) == 1
                    and judge_text is not None and brand == "知源"
                    and not (c2.get("neg_comments") or [])):
                desc2 = (c2.get("desc") or c2.get("title") or "").strip()
                if len(desc2) >= 8:
                    g2 = {"text": desc2, "comments": cms}
                    try:
                        rt = judge_text(c2, g2, pane)
                    except Exception as e:
                        log.warning("  视频正文风险判定失败: %s", e)
                        rt = ""
                    if rt:
                        c2["body_risk_text"] = rt
                        if g2.get("text_evidence"):
                            c2["text_evidence"] = g2["text_evidence"]
            # ⚠ 2026-10-08 用户报障：读完一条就关面板，否则 WeChatAppEx 视图/窗口越积越多、微信卡退
            try:
                wechat.close_video_pane(win)
            except Exception as e:
                log.debug("  关视频号面板失败: %s", e)
            return True

        vids = [c for c in fresh if c["kind"] == "video"]
        if read_videos and (vids or cfg.get_int("WX_VIDEO_TAB", 1) == 1):
            read_videos_out, used_tab = [], False
            vtab_title = f"{kw} - 视频 - {wechat.SEARCH_SUFFIX.strip(' - ')}"
            if cfg.get_int("WX_VIDEO_TAB", 1) == 1:
                ok_t, doc = wechat.open_video_tab(win, doc, kw, cache=vt_cache,
                                                  cache_path=VIDEO_TAB_F)
                if ok_t:
                    used_tab = True
                    wechat.wait_loaded(doc, timeout=20)
                    # 2026-09-24 用户：「微信的搜一搜打开视频栏后，下一栏有个最热与最新两个选项，
                    # 从这里面找」→ 视频子栏顶部的**排序筛选行**（不限|账号 ‖ 最新|最热 ‖ 时长 ‖ 范围）
                    # 要一个个切过去取卡（最新 + 最热），同一条卡只收一次（按 key 去重）。
                    sorts = [s.strip() for s in (cfg.get("WX_VIDEO_TAB_SORTS") or "最新,最热").split(",") if s.strip()]
                    if not sorts:
                        sorts = [""]
                    read_left = read_videos_max      # 每条关键词的读取预算（跨排序共用）
                    per_sort = read_videos_max if len(sorts) <= 1 else max(1, read_videos_max // len(sorts))
                    for sd in sorts:
                        if read_left <= 0:
                            break
                        try:
                            if sd and not wechat.click_video_sort(win, sd):
                                log.warning("  视频栏：切到「%s」排序失败（当前选中：%s）→ 跳过该排序",
                                            sd, wechat.video_sort_active(win) or "未知")
                                continue
                            if sd:
                                wechat.wait_loaded(doc, timeout=15)
                            wechat.scroll_feed(doc, times=cfg.get_int("WX_VIDEO_TAB_SCROLLS", 3))
                            wechat.wait_loaded(doc, timeout=15, min_h=2500)
                            grid = wechat.parse_video_grid(doc)
                            vnew, told = [], 0
                            for c2 in grid[:cfg.get_int("WX_VIDEO_TAB_TOP_N", 40)]:
                                k2 = c2.get("key")
                                if not k2 or k2 in seen_keys:
                                    continue          # 综合页 / 上一个排序已经收过同一张卡
                                blob = (c2.get("title") or "") + " " + (c2.get("desc") or "")
                                if not (kw == brand or any(t and t in blob for t in rel)):
                                    continue
                                c2["ts"] = wechat.card_ts(c2)
                                if not in_window(c2, days, tol):
                                    told += 1
                                    continue
                                seen_keys.add(k2)
                                c2["keyword"] = kw
                                c2["brand"] = brand
                                c2["载体"] = "微信视频号"
                                c2["sort"] = sd or "默认"
                                vnew.append(c2)
                            vnew.sort(key=lambda x: x.get("ts") or 0, reverse=True)   # 新的先读
                            need = min(len(vnew), read_left, per_sort)
                            log.info("  视频栏[%s]：解析 %s 张卡 → 时间窗内新增 %s 张（超窗 %s），读 %s 张",
                                     sd or "默认", len(grid), len(vnew), told, need)
                            for c2 in vnew[:need]:
                                # 2026-10-27：主动线抢占 —— 每条视频边界让位
                                if lock.yield_to_ondemand("wx", sys.argv, 0):
                                    raise _YieldToOndemand()
                                if wechat.page_title(doc) != vtab_title:
                                    log.info("  已不在视频栏（当前：%s）→ 重进", wechat.page_title(doc))
                                    ok4, doc = wechat.open_video_tab(win, doc, kw, cache=vt_cache,
                                                                     cache_path=VIDEO_TAB_F)
                                    if not ok4:
                                        log.warning("  重进视频栏失败，剩下视频放弃")
                                        break
                                    wechat.wait_loaded(doc, timeout=20)
                                    if sd and wechat.video_sort_active(win) != sd:
                                        wechat.click_video_sort(win, sd)
                                if _read_video_card(c2, "(视频栏)"):
                                    read_videos_out.append(c2)
                                    read_left -= 1
                        except Exception as e:
                            log.warning("  视频栏排序「%s」处理异常：%s", sd or "默认", e)
                else:
                    log.warning("  视频栏没打开（退回综合页的视频卡）：%s", wechat.page_title(doc))
                    # 2026-10-27：纯视频线改成「先切视频栏再抓」，综合页只在**子栏失败**时才兜底，
                    #   所以这里才去解析综合页（原来在开跑前就解析，等于先抓了一遍综合页）。
                    try:
                        okb, doc = ensure_search_page(win, doc, kw)
                        if okb:
                            wechat.wait_loaded(doc, timeout=25)
                            wechat.scroll_feed(doc, times=scrolls)
                            wechat.wait_loaded(doc, timeout=20, min_h=2500)
                            _fb = wechat.parse_feed(doc, brand)
                            vids = []
                            for _c in _fb:
                                if _c["kind"] != "video":
                                    continue
                                _c["keyword"] = kw
                                _c["brand"] = brand
                                _c["载体"] = "微信视频号"
                                _c["ts"] = wechat.card_ts(_c)
                                vids.append(_c)
                            log.info("  综合页兜底：解析到 %s 张视频卡", len(vids))
                    except Exception as e:
                        log.warning("  综合页兜底解析失败：%s", str(e)[:80])
            if not used_tab and vids:
                log.info("  点开视频读评论（综合页，最多 %s 条）", read_videos_max)
                for c in vids[:read_videos_max]:
                    if (wechat.page_title(doc) != f"{kw} - 搜一搜"
                            and wechat.video_pane(win) is None):
                        log.info("  页面已不在「%s」（当前：%s）→ 重搜", kw, wechat.page_title(doc))
                        ok3, doc = ensure_search_page(win, doc, kw)
                        if not ok3:
                            log.warning("  重搜失败，剩下视频放弃")
                            break
                        wechat.wait_loaded(doc, timeout=20)
                        wechat.scroll_feed(doc, times=scrolls)
                        wechat.wait_loaded(doc, timeout=15, min_h=2500)
                    if _read_video_card(c):
                        read_videos_out.append(c)
            # 只有**真读过的**视频才进判定池（没读到的会变成「没读到评论」噪音）
            fresh = [c for c in fresh if c["kind"] != "video"] + read_videos_out
        out += fresh + no_time + art_out
    return out, doc


def in_window(card, days: float, tol_hours: float) -> bool:
    ts = float(card.get("ts") or 0)
    if not ts:
        return False
    return ts >= time.time() - (days * 86400 + tol_hours * 3600)


def locate_for_shot(win, doc, card, max_steps: int = 28):
    """截图前把卡片控件找回来，返回它的可见坐标（找不到返回 None）。

    ⚠ 2026-09-17：搜一搜结果页是**虚拟滚动**（滚走的卡片 DOM 会被回收，控件变死），
    所以读完文章 / 换过关键词后，旧控件直接失效。这里：需要时重搜它所属关键词 →
    回到顶部 → 一档一档往下找，直到卡片重新渲染出来。
    """
    kw = card.get("keyword") or ""
    if kw and wechat.page_title(doc) != f"{kw} - 搜一搜":
        log.info("  重搜「%s」以取回卡片", kw)
        if not wechat.search_page(doc, kw):
            return None
        wechat.wait_loaded(doc, timeout=20)
        wechat.scroll_feed(doc, times=3)
        wechat.wait_loaded(doc, timeout=15, min_h=2500)
    wechat.scroll_to_top(doc, times=4)
    for _ in range(max_steps):
        try:
            cur = {x["key"]: x for x in wechat.parse_feed(doc, card.get("brand") or "")}
        except Exception:
            cur = {}
        x = cur.get(card.get("key"))
        if x is not None:
            card["ctrl"] = x["ctrl"]
            card["rect"] = x["rect"]
            return wechat.bring_into_view(win, doc, card)
        wechat.scroll_feed(doc, times=1, gap=0.7)
    return None


def get_search_doc(win, retries: int = 3):
    """拿到搜一搜的 DocumentControl；拿不到（或被重置掉了）就点左侧导航重建。"""
    for i in range(retries):
        d = wechat.document(win, want=SEARCH_KW, timeout=6)
        if d is not None and wechat.page_title(d).endswith("搜一搜"):
            return d
        log.info("拿不到搜一搜页面（第 %s 次）→ 重置", i + 1)
        nd = wechat.nav_reset(win)      # 此处没有关键词上下文，只走导航/标签行复位
        if nd is not None and wechat.page_title(nd).endswith("搜一搜"):
            return nd
        time.sleep(1.0)
    return wechat.document(win, want=SEARCH_KW, timeout=6)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--brand", default=None, help="知源 / 星核科技（默认两条都跑）")
    ap.add_argument("--kw", default=None, help="只跑一个关键词（调试用）")
    ap.add_argument("--scrolls", type=int, default=None)
    ap.add_argument("--limit", type=int, default=None, help="单品牌推送上限")
    ap.add_argument("--dry", action="store_true", help="只判定与打印，不推送")
    ap.add_argument("--reset-seen", action="store_true")
    ap.add_argument("--kind", default="all", choices=("all", "article", "video"),
                    help="只跑某一类载体：article=公众号文章 / video=视频号（默认 all 两类都跑）")
    args = ap.parse_args()
    kinds = ("video", "article") if args.kind == "all" else (args.kind,)
    setup_log()

    days = cfg.get_float("WX_FETCH_DAYS", 1)
    tol = cfg.get_float("WX_WINDOW_TOLERANCE_HOURS", 0)
    scrolls = args.scrolls if args.scrolls is not None else cfg.get_int("WX_SCROLLS", 3)
    top_n = cfg.get_int("WX_TOP_N", 15)
    limit = args.limit if args.limit is not None else cfg.get_int("WX_PUSH_LIMIT", 10)
    cooldown = cfg.get_float("WX_PUSH_COOLDOWN_HOURS", 24) * 3600

    brands = [b for b in BRANDS if (not args.brand or b == args.brand)]
    push.set_brand(brands[0] if len(brands) == 1 else "")
    push.set_line("wx")      # 微信线：知源通报走专属群（WX_ZHIPU_WECOM_WEBHOOK_URL，2026-09-19）
    for _b in (brands or [""]):
        log.info("推送路由：%s → %s", _b or "(无品牌)", [push.mask(u) for u in push.webhooks(_b)])
    log.info("微信线开跑 | 品牌=%s | 载体=%s | dry=%s | 时间窗=%s天(+%sh) | 滚动=%s | 每品牌上限=%s",
             brands, "/".join(kinds), args.dry, days, tol, scrolls, top_n)

    win = wechat.find_window()
    if win is None:
        log.error("没找到微信窗口（微信桌面端没开？）→ 退出")
        return
    doc = get_search_doc(win)
    if doc is None:
        log.error("拿不到微信页面控件 → 退出")
        return
    wechat.activate(win)
    log.info("当前页面：%s", wechat.page_title(doc))
    if not wechat.page_title(doc).endswith("搜一搜"):
        log.error("微信当前不在「搜一搜」页面（需人工点开一次）→ 退出")
        return
    # ⚠ 2026-10-27：页面卡在子页（如「xx - 听一听/贴图/账号 - 搜一搜」）时，
    #   标签行在某些子页**点不动**，硬跑会白耗十几分钟且一无所获。
    #   这里先试一次复位，仍失败就明确提示人工点一下左侧「搜一搜」，然后照常继续
    #   （综合页的文章卡兜底仍可能采到东西）。
    for _i in range(2):
        if not wechat._in_sub_tab(wechat.page_title(doc)):
            break
        log.info("页面卡在子页「%s」→ 尝试复位（第 %s 次）", wechat.page_title(doc), _i + 1)
        nd = wechat.nav_reset(win)
        if nd is not None:
            doc = nd
        time.sleep(0.8)
    if wechat._in_sub_tab(wechat.page_title(doc)):
        log.warning("⚠ 页面仍卡在子页「%s」：请在微信里点一下左侧「搜一搜」回到综合页，"
                    "否则本轮大概率 0 采集", wechat.page_title(doc))
    # 清残留标签（多标签会让「关闭」按钮不可见、也会拖慢解析）
    extra = wechat.close_all_extra(win)
    if extra:
        log.info("清掉 %s 个残留标签", extra)
        time.sleep(0.6)
        doc = wechat.document(win, want=SEARCH_KW)
        if doc is None:
            log.error("清理标签后拿不到搜一搜页面 → 退出")
            return

    # 2026-10-27：主动线优先 —— 定时线看到主动线在跑就等，跑完再接着跑（不跳过本轮）
    lock.wait_ondemand(timeout=cfg.get_float("SCHED_WAIT_ONDEMAND_MIN", 30) * 60, tag="wx")
    if not wx_lock():
        log.info("已有微信采集在跑，本轮不重复启动")
        return
    pushed = 0
    try:
        seen = {} if args.reset_seen else load_seen()
        for brand in brands:
            kws = [args.kw] if args.kw else wx_keywords(brand)
            body_risk_on = wx_body_risk_on(brand)     # 正文风险：按品牌分开（2026-09-24）
            # 知源：读文章时就把留言判掉（用 §6.1 口径）+ 给负评画红框（2026-09-18）
            jc = None
            if True:          # 2026-09-19：两个品牌都按评论区判（同小红的口径）
                def jc(card_, got_, cms_):
                    items = [{"user": x.get("user", ""), "content": x.get("text", ""),
                              "time_text": x.get("time_text", "")} for x in cms_]
                    art = {"title": card_.get("title", ""),
                           "text": (got_.get("text") or "")[:1500]}
                    idx = judge.classify_negative(art, items, brand=brand)
                    neg = []
                    for k in (idx or []):
                        if 0 <= k < len(cms_):
                            x = cms_[k]
                            neg.append({"user": x.get("user", ""),
                                        "text": x.get("text", ""),
                                        "content": x.get("text", ""),
                                        "time_text": x.get("time_text", ""),
                                        "ts": x.get("ts") or 0})
                    if neg:
                        log.info("  [读文章即判出负面 %s 条] %s → %s", len(neg),
                                 card_.get("title", "")[:20],
                                 re.sub(r"\s+", " ", neg[0]["text"])[:24])
                    return neg          # [] = 已判、无负面；异常则抛给调用方（不标记已判）
            # 正文风险回调（2026-09-24 起按品牌分开：知源→WX_TEXT_RISK_REPORT，星核公众号
            #   →WX_TEXT_RISK_REPORT_MORE）。只在「评论区没判出负面」时被 open_article 调用；
            # 判出主观负面就**趁文章标签还开着**把正文那段滚进视口 + 红框截图（关掉标签就补不了图）。
            jt = None
            if body_risk_on:
                def jt(card_, got_, doc_):
                    desc = (got_.get("text") or "").strip()
                    if len(desc) < 8:
                        return ""
                    try:
                        if not judge.text_is_subjective_negative(
                                {"title": card_.get("title", "")}, desc,
                                got_.get("comments") or []):
                            return ""
                    except Exception as e:
                        log.warning("  正文风险判定失败: %s", e)
                        return ""
                    frag = ""
                    try:
                        frag = max([x for x in re.split(r"\s+", desc) if len(x) >= 8],
                                   key=len)
                    except ValueError:
                        frag = desc[:20]
                    img = None
                    if frag:
                        try:
                            from paths import OUT_DIR
                            img = wechat.shot_text_evidence(
                                doc_, frag,
                                OUT_DIR / ("evidence_wx_%s_text.jpg" % card_.get("key", "x")),
                                win=win)
                        except Exception as e:
                            log.warning("  正文证据图失败: %s", e)
                    if img:
                        got_["text_evidence"] = img
                    return re.sub(r"\s+", " ", desc)[:40]
            _res = collect_cards(win, doc, kws, brand, scrolls, top_n, days, tol,
                                 cfg.get_int("WX_READ_ARTICLES_MAX", 8),
                                 cfg.get_int("WX_READ_ARTICLES", 1) == 1,
                                 judge_cmt=jc, kinds=kinds, judge_text=jt)
            if _res is None:
                # 2026-10-27 修复：collect_cards 让位主动线时返回 None（裸 return），
                # 原来直接解包会 TypeError 崩溃。让位 = 本轮到此为止，
                # 续跑登记（.resume_wx.json）已由 yield_to_ondemand 落盘，
                # 主动线收尾时 spawn_resume('wx') 拉起。
                log.info("[%s] 已让位主动线 → 本轮该品牌停止（续跑登记已落盘）", brand)
                break
            judge_pool, doc = _res
            log.info("[%s] 本轮判定池 %s 条（时间窗内 + 文章卡未读到时间）", brand, len(judge_pool))
            # 留言时间闸门（2026-09-18 用户：「超过三天的就不需要报了」）
            cmt_days = cfg.get_float("WX_COMMENT_MAX_AGE_DAYS", 3)
            dropped = 0
            for c in judge_pool:
                if c.get("comments"):
                    keep = [x for x in c["comments"] if comment_fresh(x, cmt_days)]
                    dropped += len(c["comments"]) - len(keep)
                    c["comments"] = keep
                # 采集时判出的负面留言也要过同一道闸门（否则 3 天前的老负评会被推出去）
                if c.get("neg_comments"):
                    keep2 = [x for x in c["neg_comments"] if comment_fresh(x, cmt_days)]
                    dropped += len(c["neg_comments"]) - len(keep2)
                    c["neg_comments"] = keep2
            if dropped:
                log.info("  留言时间闸门：丢掉 %s 条超过 %s 天的留言", dropped, cmt_days)
            if not judge_pool:
                log.info("[%s] 无候选", brand)
                continue
            hits = find_hits(judge_pool, brand, body_risk=body_risk_on)
            if hits is None:
                log.warning("[%s] 负面判定失败 → 本轮不推", brand)
                continue
            if not hits:
                log.info("[%s] 无负面", brand)
                continue
            log.info("[%s] 判定负面 %s 条", brand, len(hits))

            for i, risk in sorted(hits.items()):
                if limit and pushed >= limit:
                    log.info("  达到本轮上限，停手")
                    break
                c = judge_pool[i]
                k = c["key"]
                if c["kind"] == "article" and cfg.get_int("WX_PUSH_ARTICLES", 1) != 1:
                    log.info("  [跳过-文章卡不推（WX_PUSH_ARTICLES=0）] %s", c["title"][:26])
                    continue
                rec = seen.get(k) or {}
                if rec.get("pushed") and cooldown and (time.time() - float(rec.get("push_ts") or 0)) < cooldown:
                    log.info("  [跳过-%sh 内已通报过] %s", int(cooldown // 3600), c["title"][:26])
                    continue
                art = {"title": c["title"], "summary": c["desc"], "author": c.get("author", ""),
                       "platform": c["载体"], "url": c.get("url") or "",
                       "raw_url": c.get("url") or ""}
                note = note_of(c)
                # 2026-09-23 用户：「知源的微信和小红书……两者序号分开」→ 微信线用 <品牌>-微信 这组计数器
                seq_key = f"{brand}-微信"
                is_body = bool(c.get("body_risk"))     # 2026-09-24：正文风险（知源 + 星核公众号）
                res_ = {"interaction": {"评论": c.get("comment_total")
                                        or len(c.get("comments") or [])},
                        "comments": c.get("comments") or [],
                        "platform": c.get("载体", "微信"), "ok": True}
                replies = [] if is_body else make_replies(c, brand)   # 2026-09-29：干跑也出文案（两个品牌一致，与真推同口径）
                if is_body:
                    text = build_body_risk_text(c, brand, art, res_, 0, risk)   # 预览（序号用 0 占位）
                else:
                    text = render_push_text(c, brand, 0, risk, replies, note)
                img = (c.get("text_evidence") if is_body else None) or c.get("evidence")
                if is_body and not c.get("text_evidence"):
                    log.warning("  正文风险：没拍到正文红框图，现有截图=%s", bool(img))
                if is_body and not img:
                    # 2026-09-23 15:09 用户报障「最新的两条知源截图错了」——视频号正文风险
                    # 当时没有图，fallback 去“重搜卡片+整屏截图”，拍到的是搜索结果页。
                    # 宁可不推，也不推错图；不写 seen，下一轮会重试。
                    log.warning("  [跳过-正文风险无证据图，不推错图] %s", c["title"][:30])
                    continue
                if not img:
                    try:
                        rect = locate_for_shot(win, doc, c)
                        if not rect:                       # 兜底：拍整屏（可见区），至少留个凭证
                            rect = wechat._rect_of(doc)
                            log.info("  卡片滚不进视口 → 证据图改用整屏")
                        if rect:
                            time.sleep(0.5)
                            img = wechat.shot_rect(rect, OUT_DIR / f"evidence_wx_{k}.jpg",
                                                   bounds=wechat.window_rect(win))
                    except Exception as e:
                        log.warning("  证据图失败: %s", e)
                if args.dry:
                    log.info("[DRY] 将推送：\n%s\n（图：%s）", text, img)
                    continue
                seq = store.next_seq(seq_key)      # 只在真推时自增（干跑不吃号）
                if brand != "知源" and not is_body:
                    replies = make_replies(c, brand)
                if is_body:
                    text = build_body_risk_text(c, brand, art, res_, seq, risk)
                else:
                    text = render_push_text(c, brand, seq, risk, replies, note)
                log.info(">>> 命中微信%s，推送：\n%s", "正文风险" if is_body else "负面", text)
                if push.push_report(text, img, brand=brand):
                    pushed += 1
                    seen[k] = {"pushed": 1, "push_ts": time.time(), "title": c["title"][:60],
                               "kind": c["kind"], "brand": brand, "ts": c.get("ts") or 0}
                    save_seen(seen)
                    log.info("✅ 已推送 %s", c["title"][:30])
                else:
                    log.warning("  推送失败：%s", c["title"][:30])
        log.info("[wechat done] 推送 %s 条", pushed)
    except _YieldToOndemand:
        log.info("[wechat 让位] 主动线（群 @ 贴链接）正在跑 → 本轮在条目边界暂停，跑完自动续跑")
    finally:
        save_seen(seen)
        wx_unlock()


if __name__ == "__main__":
    main()
