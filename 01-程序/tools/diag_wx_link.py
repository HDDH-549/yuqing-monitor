# -*- coding: utf-8 -*-
"""诊断：微信「搜一搜」贴链接后，页面到底显示了什么（只读，不改任何状态）。

用法：python tools\\diag_wx_link.py "<url>"
产出：out\\_wx_link_probe.png（整窗截图）+ 控制台打印解析到的卡片。
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from collectors import wechat          # noqa: E402
from paths import OUT_DIR              # noqa: E402

url = sys.argv[1] if len(sys.argv) > 1 else ""

win = wechat.find_window(restore=True)
print("win:", bool(win))
if not win:
    raise SystemExit(1)
wechat.activate(win)
doc = wechat.document(win, timeout=12.0)
print("doc:", bool(doc), "| title:", (wechat.page_title(doc) if doc else ""))
if not doc:
    raise SystemExit(2)

if url:
    ok = wechat.search_page(doc, url)
    print("search_page:", ok, "| title now:", wechat.page_title(doc))
    wechat.wait_loaded(doc, timeout=20)
    time.sleep(2.0)

# 整窗截图
try:
    p = OUT_DIR / "_wx_link_probe.png"
    wechat.shot_rect(wechat._rect_of(doc), p, bounds=wechat.window_rect(win))
    print("shot:", p)
except Exception as e:
    print("shot failed:", str(e)[:120])

for name, fn in (("parse_article_grid", wechat.parse_article_grid),
                 ("parse_feed", wechat.parse_feed)):
    try:
        cards = fn(doc) or []
    except Exception as e:
        print(name, "ERR", str(e)[:80])
        continue
    print("== %s: %s 条" % (name, len(cards)))
    for i, c in enumerate(cards[:8], 1):
        print("   %s. %s | %s | %s" % (i, (c.get("title") or "")[:40],
                                       (c.get("author") or "")[:10],
                                       (c.get("time_text") or c.get("ts") or "")))
