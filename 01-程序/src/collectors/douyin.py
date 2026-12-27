# -*- coding: utf-8 -*-
"""抖音：详情走页内 fetch（拿真实互动量），评论走 web-extract skill（稳定）。

为什么不用「拦截页面自身请求」：
  抖音对 /video/、?modal_id= 这类页面常直接回「验证码中间页」，页面不发评论请求；
  但 **aweme/detail 接口在同一上下文里仍然可用**，评论则用官方 skill 兜底。
"""
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

import browser
from collectors.base import clean, result, to_int, to_ts

log = logging.getLogger(__name__)
NAME = "抖音"


def _find_web_extract() -> str:
    """定位 web-extract skill 的 run.py。

    ⚠ 版本目录（D:\workbuddy\versions\<ver>）会随 EasyClaw 升级变化，**不能写死**
    （曾写死 1.3.98 → 升级后目录消失 → 抖音评论永远取不到）。
    依次尝试：环境变量指向的当前版本 → versions 下最新版本目录。
    """
    cands = []
    root = (os.environ.get("OPENCLAW_INSTALL_ROOT") or "").strip()
    if root:
        cands.append(Path(root) / "skills" / "web-extract" / "run.py")
    res = (os.environ.get("OPENCLAW_RESOURCES_PATH") or "").strip()
    if res:
        cands.append(Path(res) / "cfmind" / "skills" / "web-extract" / "run.py")
    for base in (Path(r"D:\workbuddy\versions"), Path(r"C:\workbuddy\versions")):
        if base.is_dir():
            for d in sorted(base.iterdir(), reverse=True):
                cands.append(d / "resources" / "cfmind" / "skills" / "web-extract" / "run.py")
    for p in cands:
        if p.is_file():
            return str(p)
    return ""


WEB_EXTRACT = _find_web_extract()


def _vid(url: str) -> str:
    m = re.search(r"/(?:video|note)/(\d+)", url) or re.search(r"modal_id=(\d+)", url)
    return m.group(1) if m else ""


def _skill_comments(vid: str, limit: int = 30) -> List[Dict]:
    """调 web-extract：douyin video-comments（带发布时间时一并取回）。"""
    cmd = [sys.executable, WEB_EXTRACT, "--site", "douyin", "--command", "video-comments",
           "--arg", f"url=https://www.douyin.com/video/{vid}", "--arg", f"limit={limit}"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=240)
    except Exception as e:
        log.warning("web-extract 调用失败: %s", e)
        return []
    txt = (out.stdout or "").strip()
    if not txt.startswith("{"):
        log.warning("web-extract 非 JSON 输出: %s", (txt or out.stderr or "")[:200])
        return []
    try:
        js = json.loads(txt)
    except Exception:
        return []
    if not js.get("ok"):
        log.warning("web-extract 返回 ok=false: %s", str(js)[:200])
        return []
    return [{"user": c.get("nickname", ""), "content": clean(c.get("text")),
             "like": c.get("digg_count", 0) or 0,
             "ts": to_ts(c.get("create_time") or c.get("time") or c.get("createTime"))}
            for c in (js.get("data") or []) if c.get("text")]


def _page_caption(page, vid: str) -> str:
    """打开抖音视频页、读「视频真实文案」（先读 meta/title，不等自动播放/评论加载）。

    2026-10-14 用户口径：碰到视频链接要「以视频真实文案为准」——云舆给的标题
    可能跟它给的链接不是同一条视频（实测：一条标题写星核科技、链接打开却是别人的
    5090 显卡视频）。先复制（读）页面里的真实文案，避免因自动播放滚动后才读而出错。
    """
    try:
        page.goto(f"https://www.douyin.com/video/{vid}", wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(1800)                 # 只等 meta 出来
        try:
            m = page.evaluate(
                "()=>{const m=document.querySelector('meta[name=description]');return m?m.content:''}") or ""
        except Exception:
            m = ""
        if m:
            return clean(m.split(" - ")[0])
        t = (page.title() or "").strip()
        return clean(re.sub(r"\s*-\s*抖音\s*$", "", t))
    except Exception as e:
        log.debug("抖音视频页取文案失败: %s", e)
        return ""


def fetch(url: str, title: str = "") -> Dict:
    vid = _vid(url)
    if not vid:
        return result(platform=NAME, err="解析不出抖音 vid")

    inter = {}
    ts = None
    desc = ""
    page = browser.page()
    try:
        if "douyin.com" not in (page.url or ""):
            page.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(2500)
        d = browser.page_fetch_json(
            page,
            "https://www.douyin.com/aweme/v1/web/aweme/detail/?device_platform=webapp&aid=6383"
            f"&channel=channel_pc_web&aweme_id={vid}&request_source=6")
        if isinstance(d, dict):
            ad = d.get("aweme_detail") or {}
            st = (ad.get("statistics")) or {}
            for src, dst in [("digg_count", "点赞"), ("comment_count", "评论"), ("share_count", "转发"),
                             ("collect_count", "收藏"), ("play_count", "播放")]:
                n = to_int(st.get(src))
                if n is not None:
                    inter[dst] = n
            ts = to_ts(ad.get("create_time"))          # 原视频发布时间（权威）
            desc = clean(ad.get("desc") or "")          # 视频文案（相关性闸门用）
    except Exception as e:
        log.debug("抖音详情失败: %s", e)

    if not ts and vid.isdigit():                        # 兜底：aweme_id 高 32 位就是发布秒数
        ts = int(vid) >> 32

    if not desc:                                        # API 拿不到文案 → 打开视频页读真实文案
        desc = _page_caption(page, vid)                 # （2026-10-14：标题以视频真实文案为准）

    comments = _skill_comments(vid)
    return result(inter, comments, platform=NAME, ts=ts, text=desc)
