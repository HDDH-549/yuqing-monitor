# -*- coding: utf-8 -*-
"""诊断：微信主窗口 UIA 结构（左侧导航是否可见）"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import uiautomation as auto

auto.SetGlobalSearchTimeout(2)

print("=== MainWindow(mmui::MainWindow) ===")
found = []
for w in auto.GetRootControl().GetChildren():
    try:
        cn = w.ClassName or ""
        nm = w.Name or ""
    except Exception:
        continue
    if "mmui" in cn or nm == "微信":
        found.append((w, cn, nm, w.BoundingRectangle))

for w, cn, nm, r in found:
    print(f"class={cn!r} name={nm!r} rect=({r.left},{r.top},{r.right},{r.bottom}) offscreen={w.IsOffscreen}")

if not found:
    print("NO WINDOW")
    sys.exit(0)

win = found[0][0]
print("\n=== win children (depth 3) ===")


def dump(ctrl, depth=0, maxdepth=3):
    try:
        children = ctrl.GetChildren()
    except Exception:
        return
    for c in children:
        try:
            r = c.BoundingRectangle
            print("  " * depth + f"[{c.ControlTypeName}] name={c.Name!r} class={c.ClassName!r} "
                  f"rect=({r.left},{r.top},{r.right},{r.bottom}) off={c.IsOffscreen}")
        except Exception as e:
            print("  " * depth + f"<err {e}>")
            continue
        if depth < maxdepth:
            dump(c, depth + 1, maxdepth)


dump(win)
