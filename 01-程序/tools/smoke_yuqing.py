# -*- coding: utf-8 -*-
"""烟测：配置加载 + 云舆登录/列表/映射。不推送、不开浏览器、不写状态。"""
import sys
import io
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

import config as cfg          # noqa: E402
import yuqing                 # noqa: E402

print("ROOT settings:", cfg.get("YUQING_BASE_URL"), "| scheme:", cfg.get("YUQING_SCHEME_ID"))
print("platform filter:", cfg.get_list("YUQING_PLATFORM_FILTER"))
print("gap:", cfg.get_pair("GAP_MIN,GAP_MAX") if False else (cfg.get_int("GAP_MIN"), cfg.get_int("GAP_MAX")))

c = yuqing.client()
print("login ok:", c.ensure_session())
data = c.list_news(cfg.get("YUQING_SCHEME_ID"), page=1, perpage=5, days_back=1)
items = data.get("list") or []
print("total:", data.get("total"), "| 本页:", len(items))
for it in items[:5]:
    a = yuqing.to_article(it, "星核科技")
    print("  -", a["sentiment"], "|", a["author"], "|", a["title"][:32],
          "|", yuqing.normalize_url(a["raw_url"])[:70])
