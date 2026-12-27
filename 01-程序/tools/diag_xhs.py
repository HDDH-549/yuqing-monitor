# -*- coding: utf-8 -*-
"""诊断小红书搜索页为什么抓不到（登录态 / 风控 / 接口变更）。"""
import io
import sys
import time
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

import browser  # noqa: E402
from paths import OUT_DIR  # noqa: E402

KW = "星核科技"
out = []


def dump(tag, page):
    out.append(f"===== {tag} =====")
    out.append(f"URL: {page.url}")
    try:
        out.append(f"TITLE: {page.title()}")
    except Exception as e:
        out.append(f"TITLE ERR: {e}")
    try:
        out.append("BODY: " + (page.inner_text("body") or "")[:1200].replace("\n", " | "))
    except Exception as e:
        out.append(f"BODY ERR: {e}")


def main():
    apis = []
    prof = sys.argv[1] if len(sys.argv) > 1 else None
    if prof:
        browser.use_profile(prof)
    out.append(f"profile: {browser.current_profile()} -> {browser.profile_dir()}")

    ctx = browser.browser()
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.on("response", lambda r: apis.append(r.url.split("?")[0])
            if "/api/sns/web" in r.url else None)

    page.goto("https://www.xiaohongshu.com/explore", wait_until="domcontentloaded", timeout=40000)
    page.wait_for_timeout(3500)
    dump("explore", page)

    page.goto("https://www.xiaohongshu.com/search_result/?keyword=%E6%91%A9%E5%B0%94%E7%BA%BF%E7%A8%8B&source=web_search_result_notes",
              wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(9000)
    page.mouse.wheel(0, 1500)
    page.wait_for_timeout(3000)
    dump("search", page)

    out.append("API 调用: " + ", ".join(sorted(set(apis))[:30]))
    try:
        out.append("是否命中风控: " + str(browser.is_blocked(page)))
    except Exception as e:
        out.append(f"is_blocked ERR: {e}")
    try:
        img = OUT_DIR / "diag_xhs.png"
        page.screenshot(path=str(img))
        out.append(f"截图: {img}")
    except Exception as e:
        out.append(f"截图失败: {e}")

    (OUT_DIR / "diag_xhs.txt").write_text("\n".join(out), encoding="utf-8")
    print("\n".join(out))
    browser.close_browser()


if __name__ == "__main__":
    main()
