# -*- coding: utf-8 -*-
"""只读深探：枚举微信 UIA 树 depth<=14，找 Document 与导航命中情况。不做任何点击。"""
import sys, io

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

try:
    import uiautomation as auto
except Exception as e:
    print("uiautomation 不可用:", e)
    sys.exit(1)

auto.SetGlobalSearchTimeout(2)

root = auto.GetRootControl()
main = None
for w in root.GetChildren():
    try:
        if w.Name == "微信" or "Qt5" in (w.ClassName or ""):
            main = w
            break
    except Exception:
        continue

if main is None:
    print("未找到微信主窗")
    sys.exit(1)

print("MainWindow class=%r name=%r rect=%s" % (main.ClassName, main.Name, main.BoundingRectangle))

docs = []
hits = []
count = [0]


def walk(ctrl, depth):
    if depth > 14 or count[0] > 4000:
        return
    count[0] += 1
    try:
        children = ctrl.GetChildren()
    except Exception:
        return
    for c in children:
        try:
            ct = c.ControlTypeName
            nm = c.Name or ""
            r = c.BoundingRectangle
        except Exception:
            continue
        if ct == "DocumentControl" or ct == "Document":
            docs.append((depth + 1, nm, r, c))
        for kw in ("搜一搜", "发现", "聊天", "文章", "视频", "表情", "听一听", "全部"):
            if kw == nm:
                hits.append((depth + 1, ct, nm, r))
        walk(c, depth + 1)


walk(main, 0)

print("节点数=%d  Document数=%d" % (count[0], len(docs)))
for i, (d, nm, r, c) in enumerate(docs, 1):
    try:
        off = c.IsOffscreen
    except Exception:
        off = "?"
    print("  Document#%d depth=%d offscreen=%s rect=%s name=%r" % (i, d, off, r, nm))
print("导航/标签命中=%d" % len(hits))
seen = set()
for d, ct, nm, r in hits:
    key = (nm, str(r))
    if key in seen:
        continue
    seen.add(key)
    print("  hit depth=%d %s name=%r rect=%s" % (d, ct, nm, r))
