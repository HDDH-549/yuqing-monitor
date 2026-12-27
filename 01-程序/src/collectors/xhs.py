# -*- coding: utf-8 -*-
"""小红书站内搜索采集器（独立于云舆；星核科技 + 知源共用）

规则（规则书 §8 小红书）：
- 站内搜索「星核科技」「知源」；排序各取前 10 并合并：
    星核科技 = 综合 + 最新；知源 = 综合 + 最新 + 最热（站内叫「最多点赞」）
  （2026-09-14 15:44 用户：知源改成最热/最新/综合各前十条，只看评论、时间窗不变）
- 按 note id 去重（`data/xhs_seen.json`），重复帖子不重复判定/推送
- 抓笔记互动（点赞/收藏/评论/转发）+ 评论区（判定关键；没抓到评论 → 不推）

实现要点（沿用 _ref 已验证的做法）：
- 搜索列表直接拦 `so.xiaohongshu.com/api/sns/web/v2/search/notes`（返回带 xsec_token
  /作者/互动/发布时间标签），比点卡片稳。
- 「最新」排序在「筛选」面板里；`div.filter` 第一次点击常被吞 → 重试；
  点 `div.tags`（点内部 span 会被 pointer-events 拦）。
- 打开笔记必须用带 xsec_token 的地址（裸地址 302→404）；先落 explore 域再 goto。
- 复用 browser.py 的同一个 Edge 单例（同一 user_data_dir 只能有一个 Chromium）。
"""
import json
import logging
import re
import time
from pathlib import Path
from urllib.parse import quote

from paths import DATA_DIR

try:                       # 时间窗容差可配（2026-09-15）
    import config as _cfg
except Exception:          # 独立跑该模块时允许失败
    _cfg = None


def _window_tolerance_hours() -> float:
    if _cfg is None:
        return 12.0
    try:
        return float(_cfg.get_float("XHS_WINDOW_TOLERANCE_HOURS", 12))
    except Exception:
        return 12.0

log = logging.getLogger(__name__)

SEEN_F = DATA_DIR / "xhs_seen.json"

SEARCH_API = "/api/sns/web/v2/search/notes"
FEED_API = "/api/sns/web/v1/feed"
CMT_API = "/comment/page"
SEARCH_URL = "https://www.xiaohongshu.com/search_result/?keyword={kw}&source=web_search_result_notes"
NOTE_URL = "https://www.xiaohongshu.com/explore/{nid}?xsec_token={tok}&xsec_source=pc_search"
NOTE_ID_RE = re.compile(r"^[0-9a-fA-F]{16,32}$")

BRANDS = (("星核科技", "星核科技"), ("知源", "知源"))

# 每品牌的**搜索关键词组**（2026-09-16 17:39 给定；2026-09-17 09:09 精简；2026-09-19 15:33 知源加回 qcode、方启明改「知源 方启明」）
#   · 第一个是**主词**：跑「综合+最新」两栏、按 XHS_SCROLLS 深翻页
#   · 其余是**补充词**：只跑「综合」、按 XHS_SCROLLS_EXTRA 浅翻页（控总耗时）
#   · 可在 settings.env 改：XHS_KEYWORDS_ZHIPU / XHS_KEYWORDS_MORE
#   · **逗号分隔**（分隔符只有逗号/全角逗号）：词内部可以带空格，表示「同时命中两个词」的短语
#     （如 `知源 方启明`）；不要用空格当分隔符。
#   · 2026-09-17 用户：词越多→站内搜索次数越多→封号风险与工时越高，故精简
#     （星核科技去掉 星核/starcube/林晓），以下默认值同步。
KW_DEFAULTS = {
    "知源": "知源,ZGen,qcode,知源 方启明",
    "星核科技": "星核科技,沈国栋",
}
# 噪声词：标题里出现就丢（宽词「星核」会帶出星核庄园/星核定律这类无关笔记）
EXCLUDE_DEFAULTS = "星核庄园,星核定律,星核多瓦,星核曼斯克"


def _cfg_str(key, default):
    if _cfg is None:
        return default
    try:
        v = (_cfg.get(key, default) or "").strip()
        return v or default
    except Exception:
        return default


def brand_keywords(brand: str) -> list:
    """品牌 → 关键词列表（首个=主词）。

    **只按逗号切**：词内部允许空格（如「知源 方启明」＝同时命中两词的短语）。
    2026-09-19 15:33 用户要求把「方启明」改成「知源 方启明」后改的（旧版按空格也切，会把短语拆开）。
    """
    key = "XHS_KEYWORDS_MORE" if brand == "星核科技" else "XHS_KEYWORDS_ZHIPU"
    raw = _cfg_str(key, KW_DEFAULTS.get(brand, brand))
    kws = [x.strip() for x in re.split(r"[,，]+", raw) if x.strip()]
    return kws or [brand]


def relevance_keywords(brand: str) -> list:
    """品牌词（相关性闸门 XHS_REQUIRE_KW_MATCH 用）——**按品牌分开可配**。

    2026-09-17 用户要求：「判定口径要把知源和星核科技分开可自定义关键词」。
      星核科技 → `BRAND_RELEVANCE_KEYWORDS`（与云舆线同一套）
      知源     → `ZHIPU_RELEVANCE_KEYWORDS`
    没配就退回该品牌的搜索词（brand_keywords）。
    """
    key = "BRAND_RELEVANCE_KEYWORDS" if brand == "星核科技" else "ZHIPU_RELEVANCE_KEYWORDS"
    raw = _cfg_str(key, "")
    kws = [x.strip() for x in re.split(r"[,，\s]+", raw) if x.strip()]
    return kws or brand_keywords(brand)


def exclude_words(brand: str = "") -> list:
    """噪声词（标题命中即丢）——按品牌分开可配，留空回退到共用 `XHS_EXCLUDE_WORDS`。"""
    if brand == "星核科技":
        keys = ("XHS_EXCLUDE_MORE", "XHS_EXCLUDE_WORDS")
    elif brand:
        keys = ("XHS_EXCLUDE_ZHIPU", "XHS_EXCLUDE_WORDS")
    else:
        keys = ("XHS_EXCLUDE_WORDS",)
    raw = ""
    for k in keys:
        raw = _cfg_str(k, "")
        if raw:
            break
    raw = raw or EXCLUDE_DEFAULTS
    return [x.strip() for x in re.split(r"[,，]+", raw) if x.strip()]

# 排序规格：内部名 -> (显示名, 站内实际标签)
SORT_SPECS = {
    "general": ("综合", "综合"),
    "latest": ("最新", "最新"),
    "hot": ("最热", "最多点赞"),      # 站内叫「最多点赞」，即最热
    "most_comment": ("最多评论", "最多评论"),
    "most_collect": ("最多收藏", "最多收藏"),
}
# 每个品牌采集哪些排序
# 2026-09-14 15:52 用户最新口径：只做知源 → 综合 + 最新（各前 15 条，见 run_xhs.py / settings.env）
# （「最热」= 站内「最多点赞」，代码保留 hot 能力，需要时把它加回元组即可）
BRAND_SORTS = {
    "星核科技": ("general", "latest"),
    "知源": ("general", "latest"),
}


# ── 工具 ─────────────────────────────────────────────
def _clean(t):
    t = re.sub(r"\s+", " ", t or "").strip()
    return re.sub(r"<[^>]+>", "", t)


def _mk_ts(y, mo, d):
    """年月日 → 时间戳（12:00 近似）。月/日越界直接返回 0（当未知）。"""
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return 0
    try:
        return time.mktime((y, mo, d, 12, 0, 0, 0, 0, -1))
    except Exception:
        return 0


def parse_time(txt, now=None):
    """'2小时前' / '昨天 17:43' / '3天前' / '09-04' / '2025-12-05' → 粗略时间戳

    ⚠ 2026-09-16 修 bug：站内对**去年及更早**的笔记显示带年份的日期（"2025-12-05"），
    老代码用 `(\d{2})-(\d{2})` 去抠，把 "2025-12-05" 抠成了「25 月 12 日」→ mktime 归一化成
    2028 年 → 被当成「刚发的」混进 24h 窗口。今天 10:43 推出去的 4 条星核科技小红书
    （中1签赚20w / 75亿理财 / 笑不活了 / 狗都不买）全是 **2025年12月** 的旧帖，就是这么漏进来的。
    """
    now = now or time.time()
    t = (txt or "").strip()
    # 带年份：2025-12-05 / 2025/12/5 / 2025年12月5日
    m = re.search(r"(\d{4})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})", t)
    if m:
        return _mk_ts(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.search(r"(\d+)\s*分钟前", t)
    if m:
        return now - int(m.group(1)) * 60
    m = re.search(r"(\d+)\s*小时前", t)
    if m:
        return now - int(m.group(1)) * 3600
    m = re.search(r"(\d+)\s*天前", t)
    if m:
        return now - int(m.group(1)) * 86400
    if t.startswith("上周"):
        return now - 7 * 86400
    m = re.search(r"(\d+)\s*周前", t)
    if m:
        return now - int(m.group(1)) * 7 * 86400
    if t.startswith("昨天"):
        return now - 86400
    if t.startswith("今天"):
        return now - 3600
    m = re.search(r"(\d{1,2})-(\d{1,2})", t)
    if m:
        ts = _mk_ts(time.localtime(now).tm_year, int(m.group(1)), int(m.group(2)))
        # 「10-05」这种没年份的：算今年；算出来是未来 → 大概率是去年的帖，归为未知（窗口会丢）
        return ts if (ts and ts <= now + 86400) else 0
    return 0


def _load_seen():
    if SEEN_F.exists():
        try:
            return json.loads(SEEN_F.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def load_seen_ids():
    return set(_load_seen().keys())


def get_record(note_id) -> dict:
    """该笔记在 xhs_seen.json 里的原始记录（dict）；无记录返回 {}。
    用于读 `pushed` 等字段（load_seen_ids 只给 id，取不到字段）。"""
    return _load_seen().get(note_id) or {}


def mark_seen(note_id, extra=None):
    """合并写入（不覆盖已有字段，避免把 neg 评论指纹冲掉）。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    d = _load_seen()
    rec = d.get(note_id) or {}
    rec.update({"ts": time.time(), **(extra or {})})
    d[note_id] = rec
    SEEN_F.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


def comment_key(c) -> str:
    """评论指纹：user + content 的 md5（小红书接口不给评论 id）。"""
    import hashlib
    s = ((c.get("user") or "") + "|" + (c.get("content") or "")).strip()
    return hashlib.md5(s.encode("utf-8")).hexdigest()[:12]


def get_neg_keys(note_id) -> set:
    """该笔记**已通报过**的负面评论指纹（字段 `negk`，防重复推）。
    注意：旧记录的 `neg` 是「负面条数」（int），别混用。"""
    v = (_load_seen().get(note_id) or {}).get("negk") or []
    return set(v) if isinstance(v, (list, set, tuple)) else set()


def set_neg_keys(note_id, keys, extra=None):
    e = {"negk": sorted(keys)}
    if extra:
        e.update(extra)
    mark_seen(note_id, e)


def reset_seen():
    try:
        SEEN_F.unlink()
    except Exception:
        pass


# ── 搜索列表 ─────────────────────────────────────────
def _panel_open(page):
    return page.evaluate("""() => Array.from(document.querySelectorAll('div.tags'))
        .some(e => (e.innerText||'').trim() === '最新')""")


def open_sort_panel(page, tries=4):
    """点开「筛选」面板（实测第一次点击常被吞，需重试）。"""
    for _ in range(tries):
        try:
            page.locator("div.filter").first.click(timeout=5000, force=True)
        except Exception:
            pass
        page.wait_for_timeout(2300)
        if _panel_open(page):
            return True
    return False


def click_sort(page, label):
    """点排序标签（综合/最新/最多点赞…）。标签是一个 div.tags，直接点 span 会被拦住。"""
    return page.evaluate("""(lab) => {
      const leaf = Array.from(document.querySelectorAll('span,a,div')).find(e =>
        e.children.length === 0 && (e.innerText||'').trim() === lab);
      if (!leaf) return false;
      const t = leaf.closest('div.tags') || leaf.closest('div') || leaf;
      t.click();
      return true;
    }""", label)


def _parse_items(caps, keyword=""):
    """把拦截到的 search/notes 响应解成 note 列表。"""
    notes, seen_ids = [], set()
    for j in caps:
        items = (((j or {}).get("data") or {}).get("items")) or []
        for it in items:
            nid = (it or {}).get("id") or ""
            if not NOTE_ID_RE.match(nid) or nid in seen_ids:
                continue
            nc = it.get("note_card") or {}
            user = nc.get("user") or {}
            ii = nc.get("interact_info") or {}
            ttext = ""
            for tag in (nc.get("corner_tag_info") or []):
                if isinstance(tag, dict) and tag.get("type") == "publish_time":
                    ttext = tag.get("text") or ""
                    break
            inter = {}
            for src, dst in (("liked_count", "点赞"), ("collected_count", "收藏"),
                             ("comment_count", "评论"), ("share_count", "转发")):
                v = ii.get(src)
                if isinstance(v, str):
                    v = int(v) if v.strip().isdigit() else 0
                if isinstance(v, (int, float)):
                    inter[dst] = int(v)
            title = _clean(nc.get("display_title") or nc.get("title") or "")
            author = _clean(user.get("nickname") or "")
            if not (title or author):
                continue
            seen_ids.add(nid)
            notes.append({"id": nid, "title": title, "author": author,
                          "token": it.get("xsec_token") or "", "interaction_card": inter,
                          "time_text": ttext, "ts": parse_time(ttext), "keyword": keyword,
                          "url": NOTE_URL.format(nid=nid, tok=it.get("xsec_token") or "")})
    return notes


def _scroll_times() -> int:
    if _cfg is None:
        return 6
    try:
        return max(1, int(_cfg.get_int("XHS_SCROLLS", 6)))
    except Exception:
        return 6


def search_notes(page, keyword, order="general", navigate=True, scrolls=None, wait=7000):
    """搜一个关键词，拦搜索接口，返回 note 列表（含 xsec_token）。

    order: general / latest / hot / most_comment / most_collect
    （除首次 general 需 navigate，其余都在当前页面切「筛选」面板里的排序标签）
    """
    caps = []

    def on_resp(resp):
        if SEARCH_API in resp.url:
            try:
                caps.append(resp.json())
            except Exception:
                pass

    page.on("response", on_resp)
    try:
        if navigate:
            # 必须先落域，直接 goto 搜索页会挂死
            page.goto("https://www.xiaohongshu.com/explore",
                      wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2200)
            page.goto(SEARCH_URL.format(kw=quote(keyword)),
                      wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(wait)
        else:
            label = SORT_SPECS.get(order, (order, order))[1]
            if open_sort_panel(page) and click_sort(page, label):
                page.wait_for_timeout(wait)          # 切排序后列表会自动刷新
            else:
                log.warning("[xhs] 未能切到「%s」排序", label)
        # ⚠ 2026-09-16 修 bug：切排序后鼠标停在「筛选」面板上，wheel 事件全给了面板，
        # 列表根本没翻页 → 「最新」永远只有第 1 页（20 条）。修：滚之前先把鼠标移到列表区。
        _scrolls = _scroll_times() if scrolls is None else scrolls
        try:
            vp = page.viewport_size or {"width": 1280, "height": 800}
            page.mouse.move(int(vp["width"] * 0.5), int(vp["height"] * 0.6))
        except Exception:
            pass
        for _ in range(max(0, _scrolls)):
            page.mouse.wheel(0, 2400)
            page.wait_for_timeout(2500)
    except Exception as e:
        log.warning("[xhs] 搜索失败 %s: %s", keyword, str(e)[:80])
    finally:
        try:
            page.remove_listener("response", on_resp)
        except Exception:
            pass
    return _parse_items(caps, keyword)


def _scroll_times_extra() -> int:
    if _cfg is None:
        return 2
    try:
        return max(1, int(_cfg.get_int("XHS_SCROLLS_EXTRA", 2)))
    except Exception:
        return 2


def collect_brand(page, keywords, brand, top_n=10, days=3, sorts=None):
    """搜一个品牌的**一组关键词**，按排序取数、合并去重（keywords 可以是字符串或列表）。

    · **首个关键词是主词**：跑 sorts 全部栏（默认综合+最新）、每栏翻 `XHS_SCROLLS` 页；
      其余补充词只跑「综合」、翻 `XHS_SCROLLS_EXTRA` 页（2026-09-16 17:39 用户给了词表；
      两个品牌各 5 个词，全按主词深度跑会把搜索阶段拉长到一个多小时）。
    · 「最新」/「最热」靠「筛选」面板切排序；切不到时回退按发布时间倒序近似。
    · 只保留发布时间在 `days` 天内的笔记（用户 2026-09-14 11:26：「怎么上周的也爬了？」）。
    · 标题命中 `XHS_EXCLUDE_WORDS` 的直接丢（宽词「星核」会帶出星核庄园/星核定律）。
    """
    kws = [keywords] if isinstance(keywords, str) else [k for k in keywords if k]
    if not kws:
        kws = [brand]
    orders = sorts or BRAND_SORTS.get(brand, ("general", "latest"))
    groups = []
    for ki, kw in enumerate(kws):
        main = (ki == 0)
        for order in (orders if main else ("general",)):
            label = SORT_SPECS.get(order, (order, order))[0]
            notes = search_notes(page, kw, order=order, navigate=True,
                                 scrolls=None if main else _scroll_times_extra())
            if not notes and main and order == "latest":
                log.warning("[xhs] 「最新」拿不到，回退为按发布时间倒序近似")
                base = groups[0][1] if groups else []
                notes = sorted(base, key=lambda x: x["ts"], reverse=True)
            log.info("[xhs] %s：%s排序 取到 %s 条%s", kw, label, len(notes), "" if main else "（补充词）")
            groups.append((f"{label}" if main else f"{label}·{kw}", notes))
    if not any(n for _, g in groups for n in g):
        return []
    if days and days > 0:
        # 容差：旧口径是 12h（“3天前”标签粒度粗）。2026-09-15 时效收紧到 1 天后，
        # 容差改由 settings.env 的 XHS_WINDOW_TOLERANCE_HOURS 控制（默认 0 = 严格 24h）。
        limit_ts = time.time() - (days * 86400 + _window_tolerance_hours() * 3600)
        flat = [n for _, g in groups for n in g]
        dropped = [n for n in flat if not (n.get("ts") or 0) or n["ts"] < limit_ts]
        groups = [(lab, [n for n in g if (n.get("ts") or 0) >= limit_ts]) for lab, g in groups]
        if dropped:
            log.info("[xhs] %s：时间窗 %s 天 → 丢弃 %s 条旧帖（%s）", "/".join(kws), days, len(dropped),
                     ", ".join(f"{n['time_text'] or '时间未知'}|{n['title'][:12]}" for n in dropped[:6]))
    bad_words = exclude_words(brand)
    merged, ids, excl = [], set(), 0
    for lab, group in groups:
        for n in group[:top_n]:
            if n["id"] in ids:
                continue
            if any(w and w in (n.get("title") or "") for w in bad_words):
                excl += 1
                continue
            ids.add(n["id"])
            n["brand"] = brand
            n["rank"] = lab
            merged.append(n)
    if excl:
        log.info("[xhs] %s：噪声词拦住 %s 条（%s）", "/".join(kws), excl, ",".join(bad_words))
    # 2026-09-16：新的排在前面。一轮开不完时（或锁被让位），先保证新帖被看到
    merged.sort(key=lambda n: (n.get("ts") or 0), reverse=True)
    return merged


# ── 笔记详情（互动 + 评论） ──────────────────────────
def _parse_caps(caps):
    inter, cms, opened, desc = {}, [], "", ""
    for u, j in caps:
        if not isinstance(j, dict):
            continue
        d = j.get("data") or {}
        for it in (d.get("items") or []):
            if not isinstance(it, dict):
                continue
            opened = opened or (it.get("id") or "")
            nc = it.get("note_card") or {}
            if not desc:                      # 笔记正文（2026-09-15：正文风险判定要用）
                desc = _clean(nc.get("desc") or "")
            ii = nc.get("interact_info") or {}
            if ii and not inter:
                for k_src, k_dst in (("liked_count", "点赞"), ("collected_count", "收藏"),
                                     ("comment_count", "评论"), ("share_count", "转发")):
                    v = ii.get(k_src)
                    if isinstance(v, str):
                        v = int(v) if v.strip().isdigit() else 0
                    if isinstance(v, (int, float)):
                        inter[k_dst] = int(v)
        for c in (d.get("comments") or []):
            if not isinstance(c, dict):
                continue
            lk = c.get("like_count", 0)
            if isinstance(lk, str) and lk.isdigit():
                lk = int(lk)
            txt = _clean(c.get("content"))
            if txt:
                cms.append({"user": (c.get("user_info") or {}).get("nickname", ""),
                            "content": txt, "like": lk or 0})
    # 去重（2026-09-15 用户反馈）：一条笔记会触发多个接口响应（笔记 feed + 评论翻页），
    # 同一批评论会被重复带回；不去重 → 【FM总量】虚高、证据图把同一条评论圈两次、LLM 也看到重复。
    # 按 (用户, 内容) 去重、保留首次出现的顺序。
    uniq, seen_k = [], set()
    for c in cms:
        k = ((c.get("user") or "").strip(), c.get("content") or "")
        if k in seen_k:
            continue
        seen_k.add(k)
        uniq.append(c)
    if len(uniq) != len(cms):
        log.info("[xhs] 评论去重：%s → %s 条", len(cms), len(uniq))
    return inter, uniq, opened, desc


# ── 评论滚动（2026-10-27 修 bug：原来用 page.mouse.wheel 在鼠标原位滚，
#    结果滚的是**帖子卡片区**，评论区根本没动 → 抓不到下面的评论）──────────
def _comment_scroller_pos(page):
    """找到评论滚动容器的中心点，以及它当前 scrollTop。找不到返回 None。

    做法：从第一条评论往上找父级，直到遇见「真能滚」的容器
    （scrollHeight > clientHeight 且 overflowY 是 auto/scroll）；
    找不到就退而求其次，取页面里最高的可滚动 div。
    """
    try:
        return page.evaluate("""() => {
          const canScroll = e => {
            if (!e || e === document.body || e === document.documentElement) return false;
            const s = getComputedStyle(e);
            return /(auto|scroll|overlay)/.test(s.overflowY) && e.scrollHeight > e.clientHeight + 80;
          };
          const items = document.querySelectorAll('.comment-item, .parent-comment');
          let el = items.length ? items[0].parentElement : null;
          while (el && el !== document.body && !canScroll(el)) el = el.parentElement;
          if (!canScroll(el)) {
            const cands = [...document.querySelectorAll('div,section,main')].filter(canScroll);
            cands.sort((a, b) => b.scrollHeight - a.scrollHeight);
            el = cands[0] || null;
          }
          if (!el) return null;
          const r = el.getBoundingClientRect();
          return {x: Math.round(r.x + Math.min(r.width, 600) / 2),
                  y: Math.round(r.y + Math.min(r.height, 600) / 2),
                  top: Math.round(el.scrollTop),
                  h: Math.round(el.scrollHeight),
                  cls: String(el.className || '').slice(0, 60)};
        }""")
    except Exception:
        return None


def scroll_comments(page, times=2, dy=900, wait=1500):
    """在**评论区**向下滚动，触发评论懒加载。

    优先 JS 直接改容器 scrollTop（最稳，不依赖鼠标在哪）；
    若容器没动（或被虚拟滚动接管），退回到「把鼠标移到评论容器中心再滚轮」；
    再不行就退到把鼠标移到右侧区域再滚轮（小红书桌面版评论区在右半边）。
    """
    moved = 0
    for i in range(max(0, times)):
        pos = _comment_scroller_pos(page)
        before = pos["top"] if pos else -1
        done = False
        if pos:
            try:
                page.mouse.move(pos["x"], pos["y"])          # 先把鼠标挪进评论区
            except Exception:
                pass
            try:
                page.evaluate("""(dy) => {
                  const items = document.querySelectorAll('.comment-item, .parent-comment');
                  let el = items.length ? items[0].parentElement : null;
                  const canScroll = e => e && e !== document.body &&
                        /(auto|scroll|overlay)/.test(getComputedStyle(e).overflowY) &&
                        e.scrollHeight > e.clientHeight + 80;
                  while (el && el !== document.body && !canScroll(el)) el = el.parentElement;
                  if (!canScroll(el)) {
                    const c = [...document.querySelectorAll('div,section,main')].filter(canScroll)
                              .sort((a, b) => b.scrollHeight - a.scrollHeight);
                    el = c[0] || null;
                  }
                  if (el) { el.scrollTop = el.scrollTop + dy; return true; }
                  return false;
                }""", dy)
                done = True
            except Exception:
                pass
        page.wait_for_timeout(wait)
        after_pos = _comment_scroller_pos(page)
        after = after_pos["top"] if after_pos else -1
        if done and after > before:
            moved += 1
            continue
        # JS 没推动 → 鼠标滚轮（此时鼠标已在评论容器中心）
        try:
            if pos:
                page.mouse.move(pos["x"], pos["y"])
            else:
                vp = page.viewport_size or {"width": 1280, "height": 800}
                page.mouse.move(vp["width"] * 0.72, vp["height"] * 0.6)
            page.mouse.wheel(0, dy)
            page.wait_for_timeout(wait)
            if (_comment_scroller_pos(page) or {}).get("top", before) > before:
                moved += 1
        except Exception as e:
            log.debug("[xhs] 评论滚动失败: %s", str(e)[:60])
    if times:
        pos = _comment_scroller_pos(page)
        log.info("[xhs] 评论滚动 %s/%s 次 | 容器=%s scrollTop=%s 高度=%s",
                 moved, times, (pos or {}).get("cls", "?"), (pos or {}).get("top", "?"),
                 (pos or {}).get("h", "?"))
    return moved


def open_note(page, url, nid="", wait=7000, scrolls=2):
    """按带 xsec_token 的地址打开笔记，读互动 + 评论 + 正文。

    返回 (interaction, comments, opened_id, desc)；desc = 笔记正文（正文风险判定用）。
    """
    caps = []

    def on_resp(resp):
        u = resp.url
        if FEED_API in u or CMT_API in u:
            try:
                caps.append((u, resp.json()))
            except Exception:
                pass

    page.on("response", on_resp)
    try:
        page.goto("https://www.xiaohongshu.com/explore",
                  wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1500)
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(wait)
        # ⚠ 2026-10-27 修 bug：原来直接 page.mouse.wheel，鼠标停在哪个区域就滚哪个区域，
        #   实际滚的是帖子卡片 → 评论区不动、下面的评论永远抓不到。
        #   现在先定位评论容器（JS 改 scrollTop），失败再退到「鼠标移到评论区再滚轮」。
        scroll_comments(page, times=scrolls, dy=900, wait=1800)
    except Exception as e:
        log.warning("[xhs] 打开笔记失败 %s: %s", nid, str(e)[:80])
    finally:
        try:
            page.remove_listener("response", on_resp)
        except Exception:
            pass
    inter, cms, opened, desc = _parse_caps(caps)
    # DOM 兜底
    if not inter:
        try:
            dom = page.evaluate("""() => {
              const t = e => e ? (e.innerText||'').trim() : '';
              const num = s => { const m = (t(document.querySelector(s))||'').match(/(\\d+)/); return m?parseInt(m[1]):null; };
              return {like:num('.like-wrapper .count'), collect:num('.collect-wrapper .count'),
                      comment:num('.chat-wrapper .count'), share:num('.share-wrapper .count')};
            }""")
            for k, lab in (("like", "点赞"), ("collect", "收藏"), ("comment", "评论"), ("share", "转发")):
                if dom.get(k) is not None:
                    inter[lab] = dom[k]
        except Exception:
            pass
    if not cms:
        try:
            cms = page.evaluate("""() => {
              const out = [];
              document.querySelectorAll('.comment-item, .parent-comment').forEach(el => {
                const u = el.querySelector('.author .name, .name');
                const c = el.querySelector('.content .note-text, .content');
                const txt = c ? (c.innerText||'').trim().replace(/\\n+/g,' ') : '';
                if (txt) out.push({user: u?(u.innerText||'').trim():'', content: txt.slice(0,300), like: 0});
              });
              return out.slice(0, 40);
            }""")
        except Exception:
            pass
    if not desc:                              # DOM 兜底取正文
        try:
            desc = (page.evaluate("""() => {
              const e = document.querySelector('#detail-desc .note-text, #detail-desc, .desc .note-text, .desc');
              return e ? (e.innerText||'').trim().slice(0, 800) : '';
            }""") or "").strip()
        except Exception:
            pass
    return inter, [c for c in cms if c.get("content")], (opened or nid), desc


def browser_page():
    import browser as B
    return B.page()


def close_browser():
    import browser as B
    B.close_browser()


def run_once(top_n=10, brands=None, days=3, sorts=None, stop_fn=None):
    """采集各品牌的**关键词组**，返回去重后的 note 列表（未做详情抓取）。

    brands: [(关键词或关键词列表, 品牌名), ...]；关键词 == 品牌名时自动换成 settings.env 里的词组
            （XHS_KEYWORDS_ZHIPU / XHS_KEYWORDS_MORE）。
    stop_fn: 可选回调，返回 True 时**立刻收手**（主动线抢占用，2026-10-27）；已采到的照原样返回。
    """
    page = browser_page()
    out, ids = [], set()
    for keyword, brand in (brands or BRANDS):
        if stop_fn and stop_fn():
            log.info("[xhs] 主动线抢占 → 关键词组采集就地收手，已采 %s 条", len(out))
            break
        kws = brand_keywords(brand) if keyword == brand else keyword
        try:
            notes = collect_brand(page, kws, brand, top_n=top_n, days=days,
                                  sorts=(sorts or {}).get(brand) if isinstance(sorts, dict) else sorts)
        except Exception as e:
            log.warning("[xhs] 采集 %s 失败: %s", kws, str(e)[:80])
            notes = []
        for n in notes:
            if n["id"] in ids:
                continue
            ids.add(n["id"])
            out.append(n)
        time.sleep(6)
    return out
