# -*- coding: utf-8 -*-
"""微博站内搜索（不走云舆）—— 用户 2026-09-16 口径。

    「我觉得微博应该比较多，可以手动搜而不是走舆情」

做法：在已登录的浏览器里打开 **s.weibo.com 搜索页**，用「自定义时间窗」直接限定到近 N 天，
再把结果里的微博链接抠出来当候选。逐条详情/评论仍走 `collectors/weibo.py`（ajax 接口）。

为什么不用 m.weibo.cn 的搜索 API：
  · 它按**相关度**排序（实测第 1 页全是 09-07~09-12 的老帖），翻页还会被踢到登录页；
  · s.weibo.com 支持 `timescope=custom:起:止`，天然只给时间窗内的帖子。
"""
import logging
import re
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional
from urllib.parse import quote

import browser
import config as cfg

log = logging.getLogger(__name__)
NAME = "微博搜索"

SEARCH_URL = "https://s.weibo.com/weibo"
_STATUS_HREF = re.compile(r'href="(?:(?:https?:)?//)?weibo\.com/(\d+)/([A-Za-z0-9]{6,})')
_MID = re.compile(r'mid="(\d+)"')


def search_url(keyword: str, days: int = 3, page: int = 1, sort: str = "") -> str:
    """带自定义时间窗的搜索页 URL（近 N 天，含今天）。

    sort："" = 综合（默认）；"xsort=time" = 按时间（最新）。
    """
    end = datetime.now()
    start = end - timedelta(days=max(1, days) - 1)
    scope = "custom:%s:%s" % (start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"))
    extra = f"&{sort}" if sort else ""
    return (f"{SEARCH_URL}?q={quote(keyword, safe='')}&typeall=1&suball=1"
            f"&timescope={quote(scope, safe='')}&Refer=g{extra}&page={page}")


def _extract(html: str) -> List[Dict]:
    """从搜索结果 HTML 里抠出微博链接（去重、保序）。"""
    out, seen = [], set()
    for uid, bid in _STATUS_HREF.findall(html or ""):
        if bid in seen:
            continue
        seen.add(bid)
        out.append({"uid": uid, "bid": bid})
    for it, mid in zip(out, _MID.findall(html or "")):   # mid 仅作兜底保留，不参与去重
        it["mid"] = mid
    return out


def search(keyword: str, days: int = 3, max_pages: int = 2, sorts: tuple = ("",),
           keyword_fallback: str = "") -> Optional[List[Dict]]:
    """返回 `[{uid, bid, mid, url}]`；命中风控/打不开 → 返回 None（调用方回退）。

    sorts：要合并的排序栏（""=综合；“xsort=time”=最新）。默认只搜综合（兼容旧调用）。
    """
    keyword = (keyword or keyword_fallback or "").strip()
    if not keyword:
        return []
    page = browser.page()
    got: List[Dict] = []
    for s in sorts:
        s = (s or "").strip()
        label = "最新" if s else "综合"
        for p in range(1, max(1, max_pages) + 1):
            url = search_url(keyword, days=days, page=p, sort=s)
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(int(cfg.get_float("SEARCH_WAIT_SECONDS", 3.5) * 1000))
            except Exception as e:
                log.warning("%s 打开失败: %s", NAME, e)
                return got or None
            if browser.is_blocked(page):
                browser.note_blocked("微博站内搜索命中验证页", key="weibo")
                return None
            items = _extract(page.content())
            if not items:
                log.info("%s「%s」[%s] 第 %s 页无结果", NAME, keyword, label, p)
                break
            got.extend(items)
            log.info("%s「%s」[%s] 第 %s 页拿到 %s 条", NAME, keyword, label, p, len(items))
            if p < max_pages:
                time.sleep(max(1.0, cfg.get_float("SEARCH_PAGE_GAP_SECONDS", 3)))
    out, seen = [], set()
    for it in got:
        bid = it["bid"]
        if bid in seen:
            continue
        seen.add(bid)
        out.append({"uid": it.get("uid") or "", "bid": bid, "mid": it.get("mid", ""),
                    "url": f"https://weibo.com/{it.get('uid') or 0}/{bid}"})
    log.info("%s 合计去重 %s 条（关键词=%s，窗口近 %s 天，排序=%s）", NAME, len(out), keyword, days,
             "/".join("最新" if s else "综合" for s in sorts))
    return out
