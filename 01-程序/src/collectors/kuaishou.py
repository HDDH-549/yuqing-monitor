# -*- coding: utf-8 -*-
"""快手：打开视频页，拦截 kuaishou.com/graphql 的 visionCommentList / 详情。

评论懒加载不稳 → 「about:blank 重置 + 最多 3 次重试 + 轮询等 18s」。
"""
import re
from typing import Dict

import browser
from collectors.base import clean, result, to_int, to_ts

NAME = "快手"


def _target(url: str) -> str:
    m = re.search(r"/short-video/([\w-]+)", url) or re.search(r"/f/([\w-]+)", url)
    if m:
        return f"https://www.kuaishou.com/short-video/{m.group(1)}"
    return url


def fetch(url: str, title: str = "") -> Dict:
    target = _target(url)
    page = browser.page()
    inter, comments, ts = {}, [], None
    desc = ""

    for _attempt in range(3):
        caps = []

        def on_resp(resp, _c=caps):
            if "kuaishou.com/graphql" in resp.url:
                try:
                    _c.append(resp.json())
                except Exception:
                    pass

        page.on("response", on_resp)
        try:
            page.goto("about:blank")
            page.wait_for_timeout(300)
            page.goto(target, wait_until="domcontentloaded", timeout=45000)
            try:
                page.bring_to_front()
            except Exception:
                pass
        except Exception:
            pass

        for i in range(18):
            page.wait_for_timeout(1000)
            got = any(isinstance(((j or {}).get("data") or {}).get("visionCommentList"), dict)
                      for j in caps if isinstance(j, dict))
            if got and i >= 4:
                break
            if i == 6:
                try:
                    page.mouse.wheel(0, 200)
                except Exception:
                    pass
        page.wait_for_timeout(1500)
        try:
            page.remove_listener("response", on_resp)
        except Exception:
            pass

        inter, comments = {}, []
        for j in caps:
            if not isinstance(j, dict):
                continue
            d = j.get("data") or {}
            vcl = d.get("visionCommentList")
            if isinstance(vcl, dict):
                cnt = to_int(vcl.get("commentCountV2"))
                if cnt is None:
                    cnt = to_int(vcl.get("commentCount"))
                if cnt is not None:
                    inter["评论"] = cnt
                for c in (vcl.get("rootCommentsV2") or vcl.get("rootComments") or []):
                    if not isinstance(c, dict):
                        continue
                    comments.append({
                        "user": c.get("authorName") or "",
                        "content": clean(c.get("content") or c.get("commentContent")),
                        "like": to_int(c.get("likedCount") or c.get("likeCount"), 0) or 0,
                        "ts": to_ts(c.get("timestamp") or c.get("createTime") or c.get("time")),
                    })
            for key in ("visionVideoDetail", "visionPhotoDetail", "photoDetail"):
                node = d.get(key)
                if isinstance(node, dict):
                    for src, dst in [("likeCount", "点赞"), ("viewCount", "播放"), ("commentCount", "评论"),
                                     ("shareCount", "转发"), ("collectCount", "收藏")]:
                        n = to_int(node.get(src))
                        if n is not None and dst not in inter:
                            inter[dst] = n
                    if not ts:
                        ts = to_ts(node.get("timestamp") or node.get("createTime") or node.get("uploadTime"))
                    if not desc:      # 视频文案（相关性闸门用）
                        desc = clean(node.get("caption") or node.get("title") or node.get("desc") or "")
        if comments or inter.get("评论") is not None:
            break

    if browser.is_blocked(page):
        return result(platform=NAME, blocked=True, err="命中验证页")
    return result(inter, comments, platform=NAME, ts=ts, text=desc)
