# -*- coding: utf-8 -*-
"""探测云舆系统的「评论采集」付费能力：额度 / 配置 / 状态。
只做只读查询，**绝不调用 comment-collection-pay（会真的下单）**。
"""
import sys, io, json, time, hashlib
from datetime import datetime, timedelta
from pathlib import Path

REF = Path(r"C:\Users\YourName\.workbuddy\workspace\_ref")
PROJ = REF / "agent" / "new-yuqing-agent"
sys.path.insert(0, str(REF))
sys.path.insert(0, str(PROJ))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

from core.yuqing_api_fetcher import YuqingClient, _make_sign, BASE_URL, API_PREFIX, API_SECRET
from utils.config import load_config

cfg = load_config()
cli = YuqingClient()
ok = cli.ensure_session(cfg.get("YUQING_USERNAME", ""), cfg.get("YUQING_PASSWORD", ""))
print("login:", ok)
sid = cfg.get("YUQING_SCHEME_ID", "")
print("sid:", sid)


def g(ep, params=None):
    # GET 必须用真实签名算法：排序后的 k=v（含 secret+stime）再 md5
    sig, stime = _make_sign(params or {})
    r = cli.session.get(f'{BASE_URL}{API_PREFIX}{ep}', params=params or {},
                        headers={'sign': sig, 'stime': stime}, timeout=20)
    try:
        return r.json()
    except Exception:
        return {'_raw': r.text[:400], '_code': r.status_code}


def p(ep, data):
    stime = str(int(time.time()))
    sig = hashlib.md5(f'secret={API_SECRET}&stime={stime}'.encode()).hexdigest()
    r = cli.session.post(f'{BASE_URL}{API_PREFIX}{ep}', json=data,
                         headers={'sign': sig, 'stime': stime,
                                  'Content-Type': 'application/json'}, timeout=25)
    try:
        return r.json()
    except Exception:
        return {'_raw': r.text[:400], '_code': r.status_code}


for ep in ['/scheme/info/comment-collection-amount',
           '/scheme/info/comment-collection-config',
           '/scheme/info/comment-collection-detail',
           '/scheme/info/comment-collection-info',
           '/scheme/info/comment-collection-price',
           '/scheme/info/comment-collection-quota']:
    print(f"\n== {ep} ==")
    print(json.dumps(g(ep, {'sid': sid}), ensure_ascii=False)[:700])
print("\n== get-refresh-status ==")
print(json.dumps(g('/scheme/info/get-refresh-status'), ensure_ascii=False)[:400])

today = datetime.now().strftime('%Y-%m-%d')
start = (datetime.now() - timedelta(days=7)).strftime('%Y-%m-%d')
lst = p('/scheme/info/list', {'sid': sid, 'page': 1, 'perpage': 3,
                              'startDate': start + ' 00:00:00', 'endDate': today + ' 23:59:59',
                              'datyType': 4, 'sort': 'newsPosttime', 'emotion': [], 'platform': [],
                              'matchObject': ['total'], 'viewType': 1, 'searchMode': 0, 'match': 0,
                              'newsContentIpLocation': '', 'newsType': '', 'checkList': None, 'uuid': []})
items = (lst.get('data') or {}).get('list') or []
print("\n样本条数:", len(items))
if items:
    it = items[0]
    print("  title:", it.get('newsTitle', '')[:40])
    print("  newsId:", it.get('newsId'), "| uuid:", it.get('newsUuid'), "| platform:", it.get('platform'))
    print("\n== comment-list 试参（只看 collectionStatus，不付费）==")
    for body in [{'sid': sid, 'newsId': it.get('newsId')},
                 {'sid': sid, 'uuid': it.get('newsUuid')}]:
        print("  ", list(body.keys()), "->", json.dumps(p('/scheme/info/comment-list', body), ensure_ascii=False)[:300])
