# -*- coding: utf-8 -*-
"""名单（重要媒体库 ∪ KEY_MEDIA）分级 + 财经平台判定。

匹配规则（规则书 §3）：
  · 别名长度 ≥3 → 作者名**包含**别名即命中
  · 别名长度 ≤2 → 必须**完全相等**
分级：TOP1 / TOP2 / 账号 / KEY = 通报级；TOP3 = 观察级。
"""
import json
import re
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import config as cfg
from paths import IMPORTANT_MEDIA_FILE, KEY_MEDIA_FILE

REPORT_TIERS = {"TOP1", "TOP2", "账号", "KEY"}
OBSERVE_TIERS = {"TOP3"}

# 别名 → tier
_ALIASES: List[Tuple[str, str]] = []
_SHORT: Dict[str, str] = {}
_NAME2TIER: Dict[str, str] = {}
_loaded = False


def _register(name: str, tier: str):
    name = (name or "").strip()
    if not name:
        return
    if len(name) >= 3:
        _ALIASES.append((name.lower(), tier))
    else:
        _SHORT[name] = tier
    _NAME2TIER.setdefault(name, tier)


def load(force: bool = False):
    global _loaded
    if _loaded and not force:
        return
    _ALIASES.clear()
    _SHORT.clear()
    _NAME2TIER.clear()

    if IMPORTANT_MEDIA_FILE.exists():
        try:
            for it in json.loads(IMPORTANT_MEDIA_FILE.read_text(encoding="utf-8")):
                tier = str(it.get("tier") or "").strip() or "TOP3"
                names = [it.get("name") or ""] + list(it.get("aliases") or [])
                for n in names:
                    _register(n, tier)
        except Exception as e:  # pragma: no cover
            print(f"[media_lib] 读重要媒体库失败: {e}")

    if KEY_MEDIA_FILE.exists():
        for line in KEY_MEDIA_FILE.read_text(encoding="utf-8").splitlines():
            _register(line.strip(), "KEY")

    _loaded = True


def tier_of(author: str) -> Optional[str]:
    """作者命中名单则返回分级（最具体优先：TOP1/TOP2/账号 > TOP3 > KEY），否则 None。"""
    load()
    a = (author or "").strip()
    if not a:
        return None
    low = a.lower()
    hit = None
    # 长别名：包含即命中，取最长的（更具体）
    best_len = 0
    for alias, tier in _ALIASES:
        if alias in low and len(alias) > best_len:
            best_len = len(alias)
            hit = tier
    if hit:
        return hit
    # 短别名：完全相等
    if a in _SHORT:
        return _SHORT[a]
    return None




def is_report_tier(author: str) -> bool:
    return tier_of(author) in REPORT_TIERS


def is_finance_blocked(url: str = "", platform: str = "") -> bool:
    """【2026-09-23 用户口径】财经平台里**只有东方财富 / 雪球 / 股吧 三个直接过滤不管**；
    其它财经平台（同花顺、腾讯自选股、天天基金、choice、万得、中金在线、大智慧、
    韭研公社、涨乐财富通、淘股吧…）**正常看** —— 交给后续正常闸门处理。

    用户原话：「只有东方财富 雪球 股吧三个平台直接过滤不管，其它财经平台正常看，
    主要还是看舆情平台。说实话客户那边也没有主要标准，实时在变，我们就这么设定。」

    域名命中 `FINANCE_BLOCK_HOSTS`（eastmoney.com / xueqiu.com），或平台名命中
    `FINANCE_BLOCK_PLATFORMS`（东方财富/东方财富网/雪球/股吧）→ True。
    ⚠ 「淘股吧」名字里也带「股吧」，显式豁免，避免误伤。
    """
    if platform and "淘股吧" in platform:
        return False
    hosts = cfg.get_list("FINANCE_BLOCK_HOSTS")
    if url:
        host = urlsplit(url).netloc.lower()
        for h in hosts:
            h = h.lower().strip()
            if h and (host == h or host.endswith("." + h)):
                return True
    plats = cfg.get_list("FINANCE_BLOCK_PLATFORMS")
    p = platform or ""
    return any(tok and tok in p for tok in plats)






# ── 财经通稿「水文」识别（2026-09-14 新增）──────────────────
# 例：「星核科技股价跌5.04%，建信基金旗下1只基金重仓，持有3.86万股浮亏损失…」
# 这类稿件由基金持股数据自动生成，同一篇会按基金个数裂变成几十条；作者又常挂
# 「新浪财经」这类**名单内媒体名** → 绕过财经域名过滤后，按「其它平台太离谱 =
# 作者在名单」的例外被逐条抓取，把浏览器额度全吃掉（实测一轮 20+ 条）。
# 仅在**非核心平台**上启用（核心平台不过滤）。
FIN_NOISE_PATTERNS = (
    "基金旗下", "只基金重仓", "基金重仓", "基金持股", "重仓股", "机构持仓",
    "浮亏损失", "合计持有", "持股比例", "持股数量", "股东户数",
    "融资余额", "两融余额", "主力资金", "龙虎榜", "北向资金", "ETF",
)


def is_fin_noise(title: str = "", summary: str = "") -> bool:
    """标题/摘要命中财经通稿模版 → True。"""
    t = f"{title or ''} {summary or ''}"
    return any(p and p in t for p in FIN_NOISE_PATTERNS)
