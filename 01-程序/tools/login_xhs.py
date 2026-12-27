# -*- coding: utf-8 -*-
"""打开小红书登录窗口（用 xhs_profile），检测到登录成功后自动保存并退出。

用法: python tools/login_xhs.py [--minutes 12]
产物: out/xhs_login_status.txt（LOGIN_OK <uid> <nick> / LOGIN_TIMEOUT）
      out/xhs_qr.png（登录页截图——服务器 headless 时把这张图拿来看/扫）
"""
import argparse
import io
import sys
import time
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

import browser  # noqa: E402
from paths import OUT_DIR  # noqa: E402

STATUS = OUT_DIR / "xhs_login_status.txt"


def whoami(page):
    js = browser.page_fetch_json(page, "https://edith.xiaohongshu.com/api/sns/web/v2/user/me")
    d = (js or {}).get("data") or {}
    return (d.get("user_id") or ""), (d.get("nickname") or ""), bool((js or {}).get("success"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=12.0)
    ap.add_argument("--qr", default="",
                    help="登录页截图保存路径（默认 out/xhs_qr.png；服务器无桌面时用它扫码）")
    args = ap.parse_args()
    qr_path = Path(args.qr) if args.qr else (OUT_DIR / "xhs_qr.png")

    browser.use_profile("xhs")
    ctx = browser.browser()
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    try:
        page.bring_to_front()
    except Exception:
        pass
    page.goto("https://www.xiaohongshu.com/explore", wait_until="domcontentloaded", timeout=45000)

    deadline = time.time() + args.minutes * 60
    last = ""
    last_shot = 0.0
    while time.time() < deadline:
        time.sleep(5)
        # 无桌面/headless 时：定期截图，把图拿走就能用手机扫码
        if time.time() - last_shot > 10:
            last_shot = time.time()
            try:
                page.screenshot(path=str(qr_path))
                print("登录页已截图: %s" % qr_path)
            except Exception as e:
                print("截图失败: %s" % e)
        try:
            uid, nick, ok = whoami(page)
        except Exception as e:
            uid, nick, ok = "", "", False
        if uid:
            msg = f"LOGIN_OK {uid} {nick}"
            STATUS.write_text(msg, encoding="utf-8")
            print(msg)
            print("已登录，3 秒后关闭窗口并保存 profile…")
            time.sleep(3)
            browser.close_browser()
            return
        u = (page.url or "")
        if "login" in u.lower() and last != "loginpage":
            last = "loginpage"
            print("当前在登录页，请用小红书 App 扫码…")
        if ok and not uid:
            print("接口返回 success 但无 user_id，继续等待…")

    STATUS.write_text("LOGIN_TIMEOUT", encoding="utf-8")
    print("LOGIN_TIMEOUT 未在限定时间内检测到登录")
    browser.close_browser()


if __name__ == "__main__":
    main()
