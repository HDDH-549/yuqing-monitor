# -*- coding: utf-8 -*-
"""账号登录态体检（CLI 入口）—— 用法见 src/sessions.py 顶部说明。

  python tools/check_sessions.py            # 快速检测（只读 cookie，秒出）
  python tools/check_sessions.py --deep     # 深度检测（真开浏览器验一遍，慢）
  python tools/check_sessions.py --json     # 输出 JSON
  python tools/check_sessions.py --only xhs,yuqing
"""
import io
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

import argparse          # noqa: E402
import json              # noqa: E402

import sessions          # noqa: E402

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--deep", action="store_true", help="真开浏览器/发请求实测（慢，会占浏览器）")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    ap.add_argument("--only", default="", help="只测这些平台：yuqing,xhs,douyin,kuaishou,weibo")
    a = ap.parse_args()
    only = [x.strip() for x in a.only.split(",") if x.strip()] or None
    res = sessions.run(deep=a.deep, only=only)
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        print("账号登录态体检  %s%s" % ("", "（深度检测）" if a.deep else "（快速检测）"))
        print("-" * 72)
        for it in res["items"]:
            d = "" if it["daysLeft"] is None else "  剩 %.1f 天" % it["daysLeft"]
            print("%s %-16s %s%s" % (sessions.ICON.get(it["status"], "[?]"), it["name"], it["message"], d))
        s = res["summary"]
        print("-" * 72)
        print("正常 %d ｜ 快到期 %d ｜ 已过期 %d ｜ 未知 %d"
              % (s.get("ok", 0), s.get("warn", 0), s.get("expired", 0), s.get("unknown", 0)))
