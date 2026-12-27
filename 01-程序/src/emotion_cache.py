# -*- coding: utf-8 -*-
"""本地情感重判结论缓存（`data/emotion_cache.json`）。

为什么需要（规则书 §2.3，2026-09-16 用户口径 B）：
  云舆把核心平台上大量「股价大跌 / 市值腰斩」类内容标成**中性**，只看它的标签会漏。
  我们改为对「云舆=中性」的**核心平台**条目自己重判一遍；但同一条会在每小时的多轮里
  反复出现，故把结论缓存下来，避免重复烧 LLM。

值：`neg`（本地判为负面）/ `neu`（本地判为中性）。
超过 `LOCAL_REJUDGE_DAYS` 天自动作废重判；条目数超过 `MAX_ENTRIES` 时只留最新的。
"""
import json
import logging
import time
from typing import Optional

import config as cfg
from paths import DATA_DIR

log = logging.getLogger(__name__)

CACHE_FILE = DATA_DIR / "emotion_cache.json"
MAX_ENTRIES = 8000
_cache: Optional[dict] = None


def _load() -> dict:
    global _cache
    if _cache is None:
        try:
            _cache = json.loads(CACHE_FILE.read_text(encoding="utf-8")) if CACHE_FILE.exists() else {}
            if not isinstance(_cache, dict):
                _cache = {}
        except Exception as e:
            log.warning("情感缓存读取失败（忽略并重建）: %s", e)
            _cache = {}
    return _cache


def _ttl_seconds() -> float:
    return max(1, cfg.get_int("LOCAL_REJUDGE_DAYS", 7)) * 86400


def _save():
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(_load(), ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log.warning("情感缓存写入失败: %s", e)


def prune():
    """清掉过期条目 + 超量时只留最新的 MAX_ENTRIES 条。"""
    d = _load()
    cutoff = time.time() - _ttl_seconds()
    for k in [k for k, v in d.items() if float((v or {}).get("t") or 0) < cutoff]:
        d.pop(k, None)
    if len(d) > MAX_ENTRIES:
        old = sorted(d.items(), key=lambda kv: float((kv[1] or {}).get("t") or 0))
        for k, _ in old[: len(d) - MAX_ENTRIES]:
            d.pop(k, None)


def get(url: str) -> Optional[str]:
    """命中返回 `neg`/`neu`；没有或已过期返回 None（需重判）。"""
    if not url:
        return None
    it = _load().get(url)
    if not it:
        return None
    if time.time() - float(it.get("t") or 0) > _ttl_seconds():
        return None
    v = it.get("v")
    return v if v in ("neg", "neu") else None


def put(url: str, verdict: str):
    if not url or verdict not in ("neg", "neu"):
        return
    _load()[url] = {"v": verdict, "t": time.time()}
    prune()
    _save()


def stats() -> dict:
    d = _load()
    neg = sum(1 for v in d.values() if (v or {}).get("v") == "neg")
    return {"total": len(d), "neg": neg, "neu": len(d) - neg}
