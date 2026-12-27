# -*- coding: utf-8 -*-
"""只读深探 v2：枚举所有顶层微信窗口，逐个 depth<=14 扫描 Document 与导航命中。不做任何点击。"""
import sys, io

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

try:
    import uiautomation as auto
except Exception as e:
    print("uiautomation 不可用:", e)
    sys.exit(1)

auto.SetGlobalSearchTimeout(2)

root = auto.GetRootControl()
wins = []
for w in root.GetChildren():
    try:
        cls = w.ClassName or ""
        nm = w.Name or ""
        if "Qt5" in cls or nm in ("微信", "Weixin"):
            wins.append(w)
    except Exception:
        continue

print("候选顶层窗口数=%d" % len(wins))
best = None
for w in wins:
    try:
        print("  class=%r name=%r rect=%s" % (w.ClassName, w.Name, w.BoundingRectangle))
    except Exception:
        pass
    try:
        r = w.BoundingRectangle
        area = max(0, r.right - r.left) * max(0, r.bottom - r.top)
    except Exception:
        area = 0
    if best is None or area > best[0]:
        best = (area, w)

if best is None:
    print("未找到微信窗口")
    sys.exit(1)

main = best[1]
print("\n=== 选中最大面积窗口 ===")
print("class=%r name=%r rect=%s" % (main.ClassName, main.Name, main.BoundingRectangle))

docs = []
hits = []
count = [0]


def walk(ctrl, depth):
    if depth > 14 or count[0] > 6000:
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
        if ct in ("DocumentControl", "Document"):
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

ok = any("搜一搜" in (nm or "") for _, nm, _, _ in docs)
print("\n判定: %s" % ("PASS 可读到「xxx - 搜一搜」Document" if ok else "FAIL 无搜一搜 Document"))
