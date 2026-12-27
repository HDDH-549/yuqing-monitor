# -*- coding: utf-8 -*-
"""视频号评论面板诊断探针（只读为主，不改生产逻辑）。

用途：定位「点开视频 → 评论面板没打开 / 评论一条都没解析出来」的真实原因。
用法：
  python tools\\_wxvc_probe.py --kw 星核科技 --n 5 --sort 最新
"""
import io
import sys
import time
import argparse
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from collectors import wechat          # noqa: E402
import uiautomation as auto            # noqa: E402

VTAB_F = Path(__file__).resolve().parents[1] / "data" / "wx_video_tab.json"


def crect(c):
    try:
        r = c.BoundingRectangle
        return (r.left, r.top, r.right, r.bottom)
    except Exception:
        return None


def dump_buttons(pane, label):
    print("  -- %s: ButtonControl 名称含「评论」--" % label)
    for c, _ in wechat.walk(pane, 32):
        try:
            if c.ControlTypeName != "ButtonControl":
                continue
            nm = (c.Name or "").strip()
            if "评论" not in nm:
                continue
            print("     btn name=%r rect=%s" % (nm, crect(c)))
        except Exception:
            continue


def dump_pane_full(pane, label):
    print("  == FULL DUMP %s ==" % label)
    print("     pane rect:", wechat._rect_of(pane))
    i = 0
    for c, _d in wechat.walk(pane, 32):
        try:
            ct = c.ControlTypeName
            nm = (c.Name or "").strip()
            r = c.BoundingRectangle
            rr = (r.left, r.top, r.right, r.bottom)
        except Exception:
            continue
        if not nm and "Button" not in ct:
            continue
        i += 1
        if i > 160:
            print("     ...(truncated)")
            break
        print("     [%s] %r %s" % (ct, nm, rr))
    print("     nodes dumped:", i)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kw", default="星核科技")
    ap.add_argument("--n", type=int, default=5)
    ap.add_argument("--sort", default="最新")
    a = ap.parse_args()

    win = wechat.find_window()
    if win is None:
        print("找不到微信窗口")
        return
    wechat.activate(win)

    doc = None
    for d in wechat.all_documents(win):
        t = wechat.page_title(d) or ""
        if t.endswith("搜一搜"):
            doc = d
            print("当前文档:", t)
            break
    if doc is None:
        print("没有搜一搜文档")
        return

    want_tab = "%s - 视频 - 搜一搜" % a.kw
    if wechat.page_title(doc) != want_tab:
        cache = {}
        try:
            import json
            if VTAB_F.exists():
                cache = json.loads(VTAB_F.read_text(encoding="utf-8"))
        except Exception:
            cache = {}
        ok, doc = wechat.open_video_tab(win, doc, a.kw, cache=cache, cache_path=VTAB_F)
        print("open_video_tab ok=", ok, "title=", wechat.page_title(doc))
        if not ok:
            return
        wechat.wait_loaded(doc, timeout=20)

    if a.sort:
        try:
            print("切排序[%s] ok=%s" % (a.sort, wechat.click_video_sort(win, a.sort)))
        except Exception as e:
            print("切排序失败:", e)
    wechat.scroll_feed(doc, times=3)
    wechat.wait_loaded(doc, timeout=15, min_h=2500)
    grid = wechat.parse_video_grid(doc)
    print("grid 卡数:", len(grid))

    fails = 0
    tried = 0
    for idx, c in enumerate(grid[:a.n]):
        tried += 1
        print("=" * 70)
        print("CARD #%d key=%s title=%r" % (idx, c.get("key"), (c.get("title") or "")[:40]))
        rc = wechat.bring_into_view(win, doc, c)
        if not rc:
            print("  bring_into_view 失败")
            continue
        cx, cy = (rc[0] + rc[2]) // 2, (rc[1] + rc[3]) // 2
        auto.SetCursorPos(cx, cy)
        time.sleep(0.3)
        auto.Click(cx, cy)
        end, pane = time.time() + 8, None
        while time.time() < end:
            pane = wechat.video_pane(win)
            if pane is not None:
                break
            time.sleep(0.5)
        if pane is None:
            print("  pane 未出现")
            continue
        time.sleep(1.6)
        print("  pane rect:", wechat._rect_of(pane))
        print("  detail 态 _cmt_candidates:", wechat._cmt_candidates(pane)[:8])
        dump_buttons(pane, "detail")
        t0 = time.time()
        okc, tot = wechat.click_video_comment_tab(pane, want_total=True)
        print("  click_video_comment_tab -> ok=%s total=%s 用时%.1fs" % (okc, tot, time.time() - t0))
        cm = False
        for _ in range(12):
            cm = wechat._pane_comment_mode(pane)
            if cm:
                break
            time.sleep(0.5)
        cms = wechat.video_comments(pane)
        totnow = wechat.video_comment_total(pane)
        print("  after: comment_mode=%s parsed=%d total_now=%s" % (cm, len(cms), totnow))
        if not cms:
            fails += 1
            if fails <= 3:
                dump_pane_full(pane, "PARSE-0")
                dump_buttons(pane, "after")
        wechat.close_video_pane(win)
        time.sleep(0.8)
        print("  关面板后 pane:", wechat.video_pane(win))
    print("=" * 70)
    print("失败 %d / 尝试 %d" % (fails, tried))


if __name__ == "__main__":
    main()
