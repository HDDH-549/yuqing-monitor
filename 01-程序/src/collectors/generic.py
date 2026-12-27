# -*- coding: utf-8 -*-
"""通用兜底：打开页面 → 拦截页面自身发出的 JSON 响应 → 按目标 ID 过滤后挖计数/评论。

只在「没有专属适配器」的站点（其它平台的『太离谱』文章）上使用。
⚠️ 通用拦截噪声大（推荐流数据），**必须按 URL 里的数字 ID 过滤**。
"""
import re
from typing import Dict, List

import browser
from collectors.base import clean, result, to_int

NAME = "通用"

_CNT_PATTERNS = [
    (r'"(?:comment_?count|reply_?count|commentCount|totalCount|cmtCount)"\s*:\s*"?(\d+)', "评论"),
    (r'"(?:like_?count|digg_?count|likeCount|praiseCount|attitudes_count)"\s*:\s*"?(\d+)', "点赞"),
    (r'"(?:read_?count|view_?count|readCount|viewCount|play_?count)"\s*:\s*"?(\d+)', "阅读"),
    (r'"(?:share_?count|repost_?count|forward_?count|reposts_count)"\s*:\s*"?(\d+)', "转发"),
]

_CONTENT_KEYS = ("content", "text", "text_raw", "reply_text", "comment", "message")
_USER_KEYS = ("nickname", "screen_name", "user_name", "authorName", "nick", "name", "user")
_LIKE_KEYS = ("like_count", "likeCount", "like_counts", "digg_count", "praise", "likedCount", "vote")


def _deep_comments(node, out: List[Dict], depth: int = 0):
    """递归找『像评论』的 dict（有 content/text + 用户/点赞字段）。"""
    if depth > 6 or len(out) >= 50:
        return
    if isinstance(node, dict):
        content = next((node.get(k) for k in _CONTENT_KEYS if isinstance(node.get(k), str)), None)
        if content and len(content.strip()) >= 2:
            user = ""
            u = node.get("user") or node.get("user_info") or node.get("userinfo")
            if isinstance(u, dict):
                user = next((u.get(k) for k in _USER_KEYS if isinstance(u.get(k), str)), "") or ""
            else:
                user = next((node.get(k) for k in _USER_KEYS if isinstance(node.get(k), str)), "") or ""
            like = next((to_int(node.get(k), 0) for k in _LIKE_KEYS if k in node), 0) or 0
            c = clean(content)
            if c and not any(x["content"] == c for x in out):
                out.append({"user": str(user).strip(), "content": c, "like": like})
        for v in node.values():
            _deep_comments(v, out, depth + 1)
    elif isinstance(node, list):
        for v in node:
            _deep_comments(v, out, depth + 1)


def fetch(url: str, title: str = "") -> Dict:
    page = browser.page()
    caps = []

    def on_resp(resp):
        try:
            ct = (resp.headers or {}).get("content-type", "").lower()
            if "json" in ct:
                caps.append((resp.url, resp.text()))
        except Exception:
            pass

    page.on("response", on_resp)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(4500)
        for _ in range(2):
            page.mouse.wheel(0, 1200)
            page.wait_for_timeout(800)
        page.wait_for_timeout(1500)
    except Exception as e:
        return result(platform=NAME, err=f"打开页面失败: {str(e)[:80]}")
    finally:
        try:
            page.remove_listener("response", on_resp)
        except Exception:
            pass

    if browser.is_blocked(page):
        return result(platform=NAME, blocked=True, err="命中验证页")

    ids = set(re.findall(r"\d{8,}", url))
    inter, comments = {}, []
    for u, t in caps:
        if ids and not any(i in u or i in t for i in ids):
            continue
        for pat, lab in _CNT_PATTERNS:
            if lab in inter:
                continue
            m = re.search(pat, t, re.I)
            if m:
                inter[lab] = int(m.group(1))
        try:
            import json as _json
            _deep_comments(_json.loads(t), comments)
        except Exception:
            pass
    return result(inter, comments, platform=NAME)
