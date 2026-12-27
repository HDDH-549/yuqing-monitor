# -*- coding: utf-8 -*-
"""微博：PC ajax 接口（免登录实测可调）。

  · https://weibo.com/ajax/statuses/show?id={bid}                 → 转发/评论/点赞（顶层字段）
  · https://weibo.com/ajax/statuses/buildComments?...&id={mid}    → 评论列表 + total_number
"""
import re
from typing import Dict

import browser
from collectors.base import clean, parse_weibo_time, result, to_int

NAME = "微博"


def _bid(url: str) -> str:
    m = (re.search(r"weibo\.com/\d+/([A-Za-z0-9]+)", url)
         or re.search(r"/(?:detail|status)/([A-Za-z0-9]+)", url))
    return m.group(1) if m else ""


def fetch(url: str, title: str = "") -> Dict:
    bid = _bid(url)
    if not bid:
        return result(platform=NAME, err="解析不出微博 bid")
    page = browser.page()
    if not (page.url or "").startswith("https://weibo.com"):
        try:
            page.goto("https://weibo.com/", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(1500)
        except Exception:
            pass

    if browser.is_blocked(page):
        return result(platform=NAME, blocked=True, err="命中验证页")

    info = browser.page_fetch_json(page, f"https://weibo.com/ajax/statuses/show?id={bid}")
    if not isinstance(info, dict) or info.get("ok") == 0:
        return result(platform=NAME, err="statuses/show 未返回数据（可能登录态失效）")
    text = clean(info.get("text_raw") or info.get("text") or "")   # 帖文（相关性闸门用）

    inter = {
        "转发": to_int(info.get("reposts_count")),
        "评论": to_int(info.get("comments_count")),
        "点赞": to_int(info.get("attitudes_count")),
    }
    mid = info.get("id") or info.get("mid") or bid
    uid = ((info.get("user") or {}).get("id") or "")
    ts = parse_weibo_time(info.get("created_at") or "")     # 原贴发布时间（只推近 N 天靠它）
    comments = []
    j = browser.page_fetch_json(
        page,
        f"https://weibo.com/ajax/statuses/buildComments?is_reload=1&id={mid}"
        f"&is_show_bulletin=2&is_mix=0&count=20&uid={uid}&flow=0")
    if isinstance(j, dict):
        n = to_int(j.get("total_number"))
        if n is not None:
            inter["评论"] = max(n, inter.get("评论") or 0)
        for c in (j.get("data") or []):
            comments.append({
                "user": ((c.get("user") or {}).get("screen_name") or ""),
                "content": clean(c.get("text_raw") or c.get("text")),
                "like": to_int(c.get("like_counts"), 0) or 0,
                "ts": parse_weibo_time(c.get("created_at") or ""),
            })
    return result(inter, comments, platform=NAME, ts=ts, text=text)
