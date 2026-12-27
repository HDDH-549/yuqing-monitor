# -*- coding: utf-8 -*-
"""范围自检：只跑「搜索+取数」阶段，确认
  ① 只搜品牌 = 知源（不再出现星核科技）
  ② 排序 = 综合 + 最新（不含最热）
  ③ 每个排序各取前 15 条
  ④ 3 天时间窗过滤
不打开任何笔记页、不推任何东西。
"""
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import browser  # noqa: E402
import config as cfg  # noqa: E402
from collectors import xhs  # noqa: E402


def main():
    top_n = cfg.get_int("XHS_TOP_N", 15)
    days = cfg.get_int("XHS_FETCH_DAYS", 3)
    brands = [b for b in xhs.BRANDS if b[1] == "知源"]
    print("[check] 品牌 =", [b[1] for b in brands])
    print("[check] 排序 =", xhs.BRAND_SORTS.get("知源"))
    print("[check] top_n =", top_n, "| days =", days)

    browser.use_profile("xhs")
    try:
        notes = xhs.run_once(top_n=top_n, brands=brands, days=days)
    finally:
        try:
            browser.close_browser()
        except Exception:
            pass
    from collections import Counter
    c = Counter(n["brand"] for n in notes)
    print("[result] 合并去重后 = %s 条 | 品牌分布 = %s" % (len(notes), dict(c)))
    for n in notes[:5]:
        print("   -", n["brand"], "|", (n["title"] or "")[:36], "|", n["time_text"])


if __name__ == "__main__":
    main()
