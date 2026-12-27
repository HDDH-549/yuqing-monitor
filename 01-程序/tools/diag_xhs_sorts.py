# -*- coding: utf-8 -*-
"""诊断：小红书搜索页「筛选」面板里到底有哪些排序标签（确认「最热」对应哪个）。"""
import sys
import time
from pathlib import Path
from urllib.parse import quote

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import browser  # noqa: E402
from collectors import xhs  # noqa: E402


def dump_tags(page, tag=""):
    try:
        labels = page.evaluate("""() => Array.from(document.querySelectorAll('div.tags'))
            .map(e => (e.innerText||'').trim())""")
    except Exception as e:
        labels = ["<err %s>" % e]
    print("%s div.tags = %s" % (tag, labels))
    return labels


def main():
    browser.use_profile("xhs")
    page = browser.page()
    try:
        page.goto("https://www.xiaohongshu.com/explore", wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2000)
        page.goto(xhs.SEARCH_URL.format(kw=quote("知源")),
                  wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(7000)
        dump_tags(page, "[初始]")

        ok = xhs.open_sort_panel(page)
        print("筛选面板打开:", ok)
        page.wait_for_timeout(1500)
        labels = dump_tags(page, "[打开面板]")

        for lab in labels:
            if not lab:
                continue
            r = xhs.click_sort(page, lab)
            page.wait_for_timeout(3000)
            first = page.evaluate("""() => {
              const el = document.querySelector('section.note-item, div.note-item');
              return el ? (el.innerText||'').replace(/\\n+/g,' | ').slice(0,80) : '';
            }""")
            print("  点击 %-8s -> %s | 首条: %s" % (lab, r, first))
        print("\n会话是否仍登录:", "未命中登录墙" if "登录" not in (page.inner_text("body")[:2000]) else "疑似掉登录")
    finally:
        try:
            browser.close_browser()
        except Exception:
            pass


if __name__ == "__main__":
    main()
