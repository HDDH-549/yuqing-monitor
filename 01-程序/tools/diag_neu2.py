# -*- coding: utf-8 -*-
"""诊断：按主脚本真实参数（中性 + platforms=web/app/bbs + 8 页）逐页测耗时。"""
import sys, os, time, datetime as dt
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
import yuqing as Y

c = Y.client()
print("session ok:", c.ensure_session(), flush=True)

def page(n, timeout=90):
    today = dt.datetime.now().strftime("%Y-%m-%d")
    start = (dt.datetime.now() - dt.timedelta(days=3)).strftime("%Y-%m-%d")
    payload = {
        "sid": "100001", "page": n, "perpage": 100,
        "startDate": f"{start} 00:00:00", "endDate": f"{today} 23:59:59",
        "datyType": 4, "sort": "newsPosttime",
        "emotion": ["中性"], "platform": ["web", "app", "bbs"],
        "matchObject": ["total"], "viewType": 1, "searchMode": 0, "match": 0,
        "newsContentIpLocation": "", "newsType": "", "checkList": None, "uuid": [],
    }
    sig, stime = Y.make_simple_sign()
    t0 = time.time()
    try:
        r = c.session.post(f"{c.base}{Y.API_PREFIX}/scheme/info/list", json=payload,
                           headers={"sign": sig, "stime": stime,
                                    "Content-Type": "application/json"}, timeout=timeout)
        el = time.time() - t0
        j = r.json(); d = j.get("data", {}) or {}
        print(f"page={n} 耗时={el:.1f}s code={j.get('code')} total={d.get('total')} 本页={len(d.get('list') or [])}", flush=True)
        return el, (d.get("total") or 0), len(d.get("list") or [])
    except Exception as e:
        print(f"page={n} 失败 耗时={time.time()-t0:.1f}s {type(e).__name__}: {e}", flush=True)
        return 999, 0, 0

tot = 0
for i in range(1, 9):
    el, t, got = page(i)
    tot = t or tot
    if got == 0:
        break
print("汇总: total=", tot, flush=True)
