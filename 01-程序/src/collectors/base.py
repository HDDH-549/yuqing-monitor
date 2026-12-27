# -*- coding: utf-8 -*-
"""采集器公共工具 + 统一返回结构。

统一契约：
    fetch(url, title="") -> {
        "interaction": {"点赞": 12, "评论": 3, ...},
        "comments":    [{"user": str, "content": str, "like": int, "ts": float|None}, ...],
        "ok":          bool,          # 有没有拿到任何数据
        "platform":    str,
        "blocked":     bool,          # 是否命中风控/验证
        "err":         str,
        "ts":          float|None,    # **原贴发布时间**（秒级时间戳，平台权威值）
    }

⚠ `ts` 很重要（2026-09-16 用户口径）：云舆给的 `newsPosttime` 其实是**入库时间**，
不是原贴发布时间（实测一条 09-07 的抖音被判成 09-13），所以「只推近 3 天」必须靠平台自己的时间。
"""
import html
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import requests

log = logging.getLogger(__name__)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")


def clean(t: str) -> str:
    """去 HTML 标签 + 反转义 + 压空白。"""
    t = re.sub(r"<[^>]+>", "", t or "")
    t = html.unescape(t)
    return re.sub(r"\s+", " ", t).strip()


def to_int(v, default=None):
    if isinstance(v, bool):
        return default
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str) and v.strip().lstrip("-").isdigit():
        return int(v)
    return default




def req(url: str, referer: str = "", timeout: int = 12, **kw):
    try:
        return requests.get(url, headers={"User-Agent": UA, "Referer": referer},
                            timeout=timeout, **kw)
    except Exception as e:
        log.debug("requests 失败 %s: %s", url, e)
        return None






def result(interaction: Dict = None, comments: List[Dict] = None, platform: str = "",
           blocked: bool = False, err: str = "", ts=None, **extra) -> Dict:
    interaction = {k: v for k, v in (interaction or {}).items() if v is not None}
    comments = [c for c in (comments or []) if c.get("content")]
    out = {
        "interaction": interaction,
        "comments": comments,
        "ok": bool(interaction or comments),
        "platform": platform,
        "blocked": blocked,
    }
    tsv = to_ts(ts)
    if tsv:
        out["ts"] = tsv
    if err:
        out["err"] = err
    out.update(extra)
    return out


# ── 时间工具（只推「近 N 天」靠这里）──────────────────────────
_WEIBO_MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}


def to_ts(v) -> Optional[float]:
    """把各种时间写法归一成秒级时间戳：数字（秒/毫秒）、ISO、微博式字符串。"""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        n = float(v)
        return n / 1000.0 if n > 1e11 else n      # 毫秒 → 秒
    s = str(v).strip()
    if not s:
        return None
    if s.isdigit():
        n = float(s)
        return n / 1000.0 if n > 1e11 else n
    ts = parse_weibo_time(s)
    if ts:
        return ts
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
                "%Y/%m/%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt).replace(tzinfo=timezone.utc).timestamp()
        except Exception:
            continue
    return None


def parse_weibo_time(s: str) -> Optional[float]:
    """微博时间字符串：'Wed Sep 16 10:20:00 +0800 2026'（带时区偏移）。"""
    m = re.search(r"\w{3}\s+(\w{3})\s+(\d{1,2})\s+(\d{2}):(\d{2}):(\d{2})\s*([+-]\d{4})?\s*(\d{4})", s or "")
    if not m:
        return None
    mon = _WEIBO_MONTHS.get(m.group(1))
    if not mon:
        return None
    off = m.group(6) or "+0800"
    delta = timedelta(hours=int(off[1:3]), minutes=int(off[3:5]))
    if off[0] == "-":
        delta = -delta
    try:
        dt = datetime(int(m.group(7)), mon, int(m.group(2)), int(m.group(3)),
                      int(m.group(4)), int(m.group(5)), tzinfo=timezone(delta))
        return dt.timestamp()
    except Exception:
        return None


def age_days(ts, now: Optional[float] = None) -> float:
    """距现在多少天（ts 为空返回 -1，表示未知）。"""
    t = to_ts(ts)
    if not t:
        return -1.0
    import time as _t
    return ((now or _t.time()) - t) / 86400.0


