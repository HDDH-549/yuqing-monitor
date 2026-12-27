# -*- coding: utf-8 -*-
"""单条真实推送验证：抓一条指定 URL → 判负面 → 生成通报 → 推企微（文字 + 红框图）。

用途：验证「推送通路 + 证据图」是否正常（正式流程请用 run_stream.py）。
用法：python tools/push_demo.py [url]
"""
import io
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

import browser          # noqa: E402
import evidence         # noqa: E402
import judge            # noqa: E402
import push             # noqa: E402
from collectors import registry  # noqa: E402
from paths import OUT_DIR        # noqa: E402

URL = sys.argv[1] if len(sys.argv) > 1 else \
    "http://weibo.com/3122900142/RhOmLaMlo?refer_flag=1001030103_"

res = registry.fetch(URL, "微博", "")
print("互动:", res.get("interaction"), "| 评论:", len(res.get("comments") or []), "| ok:", res.get("ok"))
article = {"title": "周末有个大瓜，号称大模型第一股的知源，疯狂搞融资。短短两个月搞了两 次大规模配股，一共从市场拿走600多亿港元（含星核科技等新股跌幅对比）",
           "url": URL, "raw_url": URL, "author": "猎德華哥", "platform": "微博", "summary": ""}
neg = judge.classify_negative(article, res.get("comments") or [])
print("负面评论下标:", neg)
if not neg:
    print("没判出负面，退出"); browser.close_browser(); sys.exit(0)
text = judge.build_report_text(article, res, res["comments"], neg)
img = evidence.make_evidence(URL, [res["comments"][i]["content"] for i in neg],
                            OUT_DIR / "evidence_demo.jpg")
print("=" * 60)
print(text)
print("图:", img)
ok = push.push_report(text, img)
print("推送结果:", ok)
browser.close_browser()
