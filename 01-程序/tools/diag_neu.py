# -*- coding: utf-8 -*-
"""诊断：单独测「中性」池列表接口耗时（不动主脚本）。"""
import sys, os, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
import yuqing as Y

c = Y.client()
print("session ok:", c.ensure_session())

def timed(emotions, page=1, timeout=180):
    import datetime as dt
    today = dt.datetime.now().strftime("%Y-%m-%d")
    start = (dt.datetime.now() - dt.timedelta(days=3)).strftime("%Y-%m-%d")
    payload = {
        "sid": "100001", "page": page, "perpage": 100,
        "startDate": f"{start} 00:00:00", "endDate": f"{today} 23:59:59",
        "datyType": 4, "sort": "newsPosttime",
        "emotion": list(emotions), "platform": [],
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
        j = r.json()
        d = j.get("data", {}) or {}
        print(f"emotion={emotions} HTTP={r.status_code} 耗时={el:.1f}s code={j.get('code')} total={d.get('total')} 本页={len(d.get('list') or [])}")
    except Exception as e:
        print(f"emotion={emotions} 失败 耗时={time.time()-t0:.1f}s: {type(e).__name__}: {e}")

timed(["中性"])
