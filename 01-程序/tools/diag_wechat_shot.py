# -*- coding: utf-8 -*-
"""截图：微信窗口当前状态"""
import sys, os, datetime
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from PIL import ImageGrab
import uiautomation as auto

auto.SetGlobalSearchTimeout(2)
root = auto.GetRootControl()
target = None
for w in root.GetChildren():
    try:
        nm, cn = w.Name, w.ClassName or ""
    except Exception:
        continue
    if "mmui" in cn:
        target = w
        break
if target is None:
    print("no window")
    sys.exit(1)
r = target.BoundingRectangle
out = os.path.join(os.path.dirname(__file__), "..", "out")
os.makedirs(out, exist_ok=True)
p = os.path.abspath(os.path.join(out, "diag_wechat_state.png"))
ImageGrab.grab(bbox=(r.left, r.top, r.right, r.bottom)).save(p)
print(p)
