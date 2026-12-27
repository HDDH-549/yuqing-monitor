# -*- coding: utf-8 -*-
"""抓单条链接正文，打印成「对话里能直接读」的格式（不调 LLM，出稿交给对话侧）。

  python tools\\grab_link.py <url>
  python tools\\grab_link.py "<整条消息，脚本自己抠第一条链接>"
  python tools\\grab_link.py <url> --max 12000      # 正文上限（默认 8000）
  python tools\\grab_link.py <url> --no-browser     # 禁用无痕 Edge 兜底（快，但动态页可能抓不到）
  python tools\\grab_link.py <url> --save           # 正文另存 data\\_link_tmp\\<hash>.txt

与企微机器人共用同一套抓取实现（src/aibot_link2template.fetch_article），
所以「对话里出稿」和「群里 @机器人 出稿」看到的是同一份正文，口径一致。

退出码：0=抓到，2=没链接，3=抓取失败。
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aibot_link2template import extract_urls, fetch_article  # noqa: E402

TMP = ROOT / "data" / "_link_tmp"


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("text", help="URL，或含 URL 的整条消息")
    ap.add_argument("--max", type=int, default=8000, help="正文最大字符数（默认 8000）")
    ap.add_argument("--no-browser", action="store_true", help="不做无痕 Edge 兜底")
    ap.add_argument("--save", action="store_true", help="正文另存文件")
    ap.add_argument("--json", action="store_true", help="只输出 JSON（机器读）")
    a = ap.parse_args()

    urls = extract_urls(a.text)
    if not urls:
        print("NO_URL 消息里没有 http/https 链接")
        return 2

    url = urls[0]
    art = fetch_article(url, browser_fallback=not a.no_browser)

    if not art.get("ok"):
        print(f"FAIL {art.get('error', '未知原因')}")
        print(f"URL: {url}")
        if len(urls) > 1:
            print(f"（另有 {len(urls)-1} 条链接，未处理）")
        return 3

    text = art.get("text") or ""
    truncated = len(text) > a.max
    body = text[:a.max]

    if a.save:
        TMP.mkdir(parents=True, exist_ok=True)
        p = TMP / (hashlib.md5(url.encode("utf-8")).hexdigest()[:12] + ".txt")
        p.write_text(f"{art.get('title','')}\n{url}\n\n{text}", encoding="utf-8")
        art["saved"] = str(p)

    if a.json:
        out = dict(art)
        out["text"] = body
        out["truncated"] = truncated
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    print(f"OK chars={art.get('chars', 0)}" + ("  (已截断显示)" if truncated else ""))
    print(f"URL: {url}")
    print(f"HOST: {art.get('host', '')}")
    print(f"TITLE: {art.get('title', '')}")
    print(f"AUTHOR: {art.get('author', '')}")
    print(f"PUBLISH: {art.get('publish', '')}")
    if art.get("saved"):
        print(f"SAVED: {art['saved']}")
    if len(urls) > 1:
        print(f"（另有 {len(urls)-1} 条链接，只处理了第一条）")
    print("---TEXT---")
    print(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
