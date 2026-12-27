# -*- coding: utf-8 -*-
"""采集器路由：URL → 对应平台的抓取函数。

核心平台（微博/抖音/快手）走专属适配器；其余走通用兜底。
小红书不经这里（由 run_xhs.py 走站内搜索采集器，云舆给的小红书链接直接丢）。
"""
import logging
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import config as cfg
from collectors import douyin, generic, kuaishou, weibo
from collectors.base import result

log = logging.getLogger(__name__)

# 顺序敏感：先精确域名
ROUTES = [
    (("weibo.com", "m.weibo.cn"), weibo.fetch, "微博"),
    (("douyin.com", "iesdouyin.com"), douyin.fetch, "抖音"),
    (("kuaishou.com",), kuaishou.fetch, "快手"),
]

# 明确不支持（不开浏览器，直接返回）
UNSUPPORTED = {
    "mp.weixin.qq.com": "微信公众号（评论/阅读量无公开接口，二期）",
    "weixin.qq.com": "微信（二期）",
    "channels.weixin.qq.com": "微信视频号（二期）",
}


def route_of(url: str):
    host = urlsplit(url).netloc.lower()
    for doms, fn, name in ROUTES:
        if any(host == d or host.endswith("." + d) for d in doms):
            return fn, name
    for dom, why in UNSUPPORTED.items():
        if host == dom or host.endswith("." + dom):
            return None, why
    return generic.fetch, "通用"


def is_core_host(url: str) -> bool:
    host = urlsplit(url).netloc.lower()
    cores = cfg.get_list("CORE_HOSTS")
    return any(host == c or host.endswith("." + c) for c in cores)


def fetch(url: str, platform: str = "", title: str = "") -> Dict:
    fn, name = route_of(url)
    if fn is None:
        return result(platform=name, err=f"平台不支持：{name}")
    return fn(url, title)
