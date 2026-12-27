# -*- coding: utf-8 -*-
"""标定微信左侧「搜一搜」入口坐标。

用法：
  1. 把鼠标**悬停在**微信左侧「发现」面板的「搜一搜」上（不要点）
  2. 运行： python tools\\calib_nav.py
  3. 脚本会读光标位置并写进 config\\settings.env 的 WX_NAV_SS_POS

为什么要它：左侧导航在 UIA 里是 0×0 的 Label，按名字点不到；页面卡死或标签页被关掉时，
按坐标点「搜一搜」是最可靠的复位手段（2026-10-27 实测：一点即回干净首页、无障碍树恢复）。

⚠ 换窗口尺寸/分辨率后要重新标定（默认值对应最大化 1920×1080）。
"""
import ctypes
import ctypes.wintypes as wt
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SETTINGS = ROOT / "config" / "settings.env"


def main():
    import argparse
    ap = argparse.ArgumentParser(description="标定微信左侧导航坐标")
    ap.add_argument("--target", choices=("fx", "ss"), default="ss",
                    help="fx = 最左侧「发现」图标（展开面板用）；ss = 面板里的「搜一搜」行")
    args = ap.parse_args()
    key = "WX_NAV_FX_POS" if args.target == "fx" else "WX_NAV_SS_POS"
    u = ctypes.windll.user32
    pt = wt.POINT()
    u.GetCursorPos(ctypes.byref(pt))
    x, y = pt.x, pt.y
    print(f"光标位置： x={x} y={y}  →  写入 {key}")

    try:
        import uiautomation as auto
        c = auto.ControlFromPoint(x, y)
        if c is not None:
            print(f"该点控件： {c.ControlTypeName} name={c.Name!r}")
    except Exception as e:
        print(f"（UIA 取点失败：{e}）")

    if not SETTINGS.exists():
        print(f"找不到 {SETTINGS}")
        sys.exit(1)

    text = SETTINGS.read_text(encoding="utf-8")
    line = f"{key}={x},{y}"
    if re.search(rf"^{key}=.*$", text, re.M):
        text = re.sub(rf"^{key}=.*$", line, text, flags=re.M)
    else:
        text = text.rstrip() + f"\n\n# 左侧导航坐标（tools\\calib_nav.py 标定）\n{line}\n"
    SETTINGS.write_text(text, encoding="utf-8")
    print(f"已写入 settings.env： {line}")


if __name__ == "__main__":
    main()
