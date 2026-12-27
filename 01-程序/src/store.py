# -*- coding: utf-8 -*-
"""持久状态（sqlite）：已抓 seen / 已推 pushed / 待观察队列 observation。

单文件 `data/store.db`，同进程串行访问（sqlite + 线程锁）。
"""
import json
import sqlite3
import threading
import time
from typing import Dict, List, Optional

from paths import DATA_DIR

DB_FILE = DATA_DIR / "store.db"
_lock = threading.RLock()   # 可重入：conn() 会在持锁时被调用
_conn: Optional[sqlite3.Connection] = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS seen (
    url      TEXT PRIMARY KEY,
    ts       REAL,
    platform TEXT,
    title    TEXT
);
CREATE TABLE IF NOT EXISTS pushed (
    url      TEXT PRIMARY KEY,
    ts       REAL,
    title    TEXT,
    platform TEXT,
    brand    TEXT
);
CREATE TABLE IF NOT EXISTS observation (
    url           TEXT PRIMARY KEY,
    added_ts      REAL,
    last_check_ts REAL,
    checks        INTEGER DEFAULT 0,
    status        TEXT DEFAULT 'pending',   -- pending | upgraded | expired
    brand         TEXT,
    author        TEXT,
    title         TEXT,
    platform      TEXT,
    sentiment     TEXT,
    tier          TEXT
);
CREATE INDEX IF NOT EXISTS idx_obs_status ON observation(status, last_check_ts);
CREATE TABLE IF NOT EXISTS seq_counter (
    brand TEXT,
    day   TEXT,
    n     INTEGER DEFAULT 0,
    PRIMARY KEY (brand, day)
);
"""


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        with _lock:
            if _conn is None:
                _conn = sqlite3.connect(str(DB_FILE), check_same_thread=False)
                _conn.executescript(SCHEMA)
                try:    # 老库升级：pushed.brand（知源今日推送序号用）
                    _conn.execute("ALTER TABLE pushed ADD COLUMN brand TEXT")
                except sqlite3.OperationalError:
                    pass
                _conn.commit()
    return _conn


def _exec(sql: str, args=()):
    with _lock:
        c = conn()
        cur = c.execute(sql, args)
        c.commit()
        return cur


def _query(sql: str, args=()) -> List[tuple]:
    with _lock:
        return conn().execute(sql, args).fetchall()


# ── seen / pushed ───────────────────────────────────────────
def is_seen(url: str) -> bool:
    return bool(_query("SELECT 1 FROM seen WHERE url=?", (url,)))


def mark_seen(url: str, platform: str = "", title: str = ""):
    _exec("INSERT OR REPLACE INTO seen(url, ts, platform, title) VALUES(?,?,?,?)",
          (url, time.time(), platform, title))


def is_pushed(url: str) -> bool:
    return bool(_query("SELECT 1 FROM pushed WHERE url=?", (url,)))


def is_pushed_note(note_id: str) -> bool:
    """按 note id 模糊匹配（xsec_token 会变，URL 字串可能对不上）。"""
    if not note_id:
        return False
    return bool(_query("SELECT 1 FROM pushed WHERE url LIKE ?", ("%" + note_id + "%",)))


def mark_pushed(url: str, title: str = "", platform: str = "", brand: str = ""):
    _exec("INSERT OR REPLACE INTO pushed(url, ts, title, platform, brand) VALUES(?,?,?,?,?)",
          (url, time.time(), title, platform, brand))






def peek_seq(brand: str = "") -> int:
    """只读：看一眼「下一个会用到的号」，**不自增**（干跑/预览用，别把号吃空）。"""
    day = time.strftime("%Y%m%d")
    c = conn()
    row = c.execute("SELECT n FROM seq_counter WHERE brand=? AND day=?", (brand, day)).fetchone()
    return (int(row[0]) if row else 0) + 1


def next_seq(brand: str = "") -> int:
    """取「当日通报序号」并 **原子自增**（品牌 + 日期维度），从 1 开始、只增不重。

    与 pushed 表行数解耦：每一次真正发出的通报（包括同一帖的后续通报）都占一个号，
    因此不会出现多条推送共用一个编号的情况。
    """
    day = time.strftime("%Y%m%d")
    with _lock:
        c = conn()
        c.execute("INSERT OR IGNORE INTO seq_counter(brand, day, n) VALUES(?,?,0)", (brand, day))
        c.execute("UPDATE seq_counter SET n = n + 1 WHERE brand=? AND day=?", (brand, day))
        c.commit()
        row = c.execute("SELECT n FROM seq_counter WHERE brand=? AND day=?", (brand, day)).fetchone()
    return int(row[0]) if row else 1


# ── 待观察队列 ──────────────────────────────────────────────
def obs_add(url: str, brand: str = "", author: str = "", title: str = "",
            platform: str = "", sentiment: str = "", tier: str = ""):
    now = time.time()
    _exec("""INSERT OR IGNORE INTO observation
             (url, added_ts, last_check_ts, checks, status, brand, author, title, platform, sentiment, tier)
             VALUES(?,?,?,0,'pending',?,?,?,?,?,?)""",
          (url, now, now, brand, author, title, platform, sentiment, tier))


def obs_due(interval_hours: float = 4, limit: int = 50, url_contains: Optional[List[str]] = None) -> List[Dict]:
    """到期（距上次复查 >= interval）的 pending 条目。"""
    cutoff = time.time() - interval_hours * 3600
    rows = _query("""SELECT url, added_ts, last_check_ts, checks, brand, author, title, platform, sentiment, tier
                     FROM observation
                     WHERE status='pending' AND (last_check_ts=0 OR last_check_ts<=?)
                     ORDER BY added_ts ASC LIMIT ?""", (cutoff, limit * 3))
    out = []
    for r in rows:
        url = r[0]
        if url_contains and not any(s in url for s in url_contains):
            continue
        out.append({"url": url, "added_ts": r[1], "last_check_ts": r[2], "checks": r[3],
                    "brand": r[4], "author": r[5], "title": r[6], "platform": r[7],
                    "sentiment": r[8], "tier": r[9]})
        if len(out) >= limit:
            break
    return out


def obs_update(url: str, status: str = "pending"):
    _exec("UPDATE observation SET last_check_ts=?, checks=checks+1, status=? WHERE url=?",
          (time.time(), status, url))




def obs_expire_old(lifetime_hours: float) -> int:
    """超过寿命（按**加入队列时间**算）的 pending 条目置为 expired。

    2026-09-16 用户口径：一周前的内容不要再推——待观察队列不清就会在几天后
    把老帖又复查一遍、突然推出去（`OBSERVE_LIFETIME_HOURS` 以前定义了但没用上）。
    """
    if not lifetime_hours or lifetime_hours <= 0:
        return 0
    cutoff = time.time() - float(lifetime_hours) * 3600
    cur = _exec("UPDATE observation SET status='expired' "
                "WHERE status='pending' AND added_ts<?", (cutoff,))
    return cur.rowcount or 0


