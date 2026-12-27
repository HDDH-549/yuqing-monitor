# -*- coding: utf-8 -*-
"""清理废数据（一次性 / 可重复跑）。

只清「可再生」或「明确过期」的东西，**绝不碰台账核心**：
  保护名单：data\\store.db（先备份再改）、data\\*_seen.json、data\\emotion_cache.json、config\\settings.env

清理项（默认阈值见参数；**2026-11-04 起默认保留一周**）：
  ① out\\_*.png            —— 排障截图（我调试时留下的一次性图片），无年龄限制
  ② out\\evidence_*.jpg    —— 证据图，超过 --days-evidence 天（默认 7）
  ③ __pycache__           —— 字节码缓存，随时重建
  ④ logs\\*.log/.out/.txt  —— 超过 --days-log 天（默认 7）
  ⑤ data\\.resume_*.json   —— 超过 --resume-hours 小时（默认 24）的续跑登记
  ⑥ data\\.*_running       —— pid 已死的僵尸锁
  ⑦ *.tmp / *.bak.tmp     —— 临时文件
  ⑦b data\\store.db.bak-*  —— 旧的数据库备份，超过 --days-dbbak 天（默认 7），**永远留最新一份**
  ⑧ store.db:observation  —— 超过 --days-obs 天（默认 30）的「待观察」行
  ⑨ store.db:seen         —— 超过 --days-seen 天（默认 90，极度保守；时间窗最长 3 天）

用法：
  python tools\\cleanup_junk.py            # 只报告，不删（dry-run）
  python tools\\cleanup_junk.py --apply    # 真的删
"""
import argparse
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

DATA = ROOT / "data"
OUT = ROOT / "out"
LOGS = ROOT / "logs"

PROTECT = {
    DATA / "store.db",
    DATA / "wx_seen.json",
    DATA / "xhs_seen.json",
    DATA / "huixi_seen.json",
    DATA / "emotion_cache.json",
    DATA / "block_streak.json",
    DATA / "session_status.json",
    ROOT / "config" / "settings.env",
}


def _size(p: Path) -> int:
    try:
        return p.stat().st_size if p.is_file() else 0
    except Exception:
        return 0


def _old(p: Path, seconds: float) -> bool:
    try:
        return (time.time() - p.stat().st_mtime) > seconds
    except Exception:
        return False


def _pid_alive(pid: int) -> bool:
    try:
        import lock as _lock
        return _lock._pid_alive(int(pid))
    except Exception:
        return True          # 判断不了就当活着，别误删


def main():
    ap = argparse.ArgumentParser(description="清理废数据（默认 dry-run）")
    ap.add_argument("--apply", action="store_true", help="真的删除（不加只报告）")
    ap.add_argument("--days-evidence", type=float, default=7)
    ap.add_argument("--days-log", type=float, default=7)
    ap.add_argument("--days-dbbak", type=float, default=7)
    ap.add_argument("--days-obs", type=float, default=30)
    ap.add_argument("--days-seen", type=float, default=90)
    ap.add_argument("--resume-hours", type=float, default=24)
    args = ap.parse_args()
    act = args.apply

    plan = []          # [(描述, [文件...], 字节)]
    total_files = 0

    # ① 排障截图
    shots = [p for p in OUT.glob("_*") if p.is_file() and p.suffix.lower() in (".png", ".jpg")]
    if shots:
        plan.append((f"out 排障截图（_*.png）", shots, sum(_size(p) for p in shots)))

    # ② 过期证据图
    ev = [p for p in OUT.glob("evidence_*") if p.is_file() and _old(p, args.days_evidence * 86400)]
    if ev:
        plan.append((f"证据图（>{args.days_evidence:.0f} 天）", ev, sum(_size(p) for p in ev)))

    # ③ __pycache__
    caches = [p for p in ROOT.rglob("__pycache__") if p.is_dir()]
    csize = sum(_size(f) for d in caches for f in d.rglob("*") if f.is_file())
    if caches:
        plan.append((f"__pycache__ 目录", caches, csize))

    # ④ 旧日志：.log + .out + .txt
    #   2026-11-04 补：以前只匹配 *.log，但 logs\ 里还有一堆子进程重定向出来的 *.out
    #   （run_wechat_*.out / auto_*.out / wx_round_*.out）和 stderr 转储 *.txt，一直没人清。
    old_logs = []
    for pat in ("*.log", "*.out", "*.txt"):
        old_logs += [p for p in LOGS.glob(pat) if p.is_file() and _old(p, args.days_log * 86400)]
    if old_logs:
        plan.append((f"日志 .log/.out/.txt（>{args.days_log:.0f} 天）", old_logs,
                     sum(_size(p) for p in old_logs)))

    # ⑤ 续跑登记
    res = [p for p in DATA.glob(".resume_*.json") if _old(p, args.resume_hours * 3600)]
    if res:
        plan.append((f"续跑登记（>{args.resume_hours:.0f} 小时）", res, sum(_size(p) for p in res)))

    # ⑥ 僵尸锁
    dead = []
    for p in DATA.glob(".*_running"):
        try:
            info = json.loads(p.read_text(encoding="utf-8"))
            if not _pid_alive(int(info.get("pid") or 0)):
                dead.append(p)
        except Exception:
            dead.append(p)          # 坏文件也算废
    if dead:
        plan.append(("僵尸锁（pid 已死）", dead, sum(_size(p) for p in dead)))

    # ⑦ 临时文件
    tmps = [p for p in list(ROOT.glob("*.tmp")) + list(DATA.glob("*.tmp"))]
    if tmps:
        plan.append(("临时文件 *.tmp", tmps, sum(_size(p) for p in tmps)))

    # ⑦b 旧的数据库备份（cleanup 自己 generated 的 store.db.bak-*）
    #   **永远保留最新一份**，其余超过 N 天才删（2026-11-04 补：以前只产不删，会越堆越多）
    baks = sorted(DATA.glob("store.db.bak-*"), key=lambda p: p.stat().st_mtime, reverse=True)
    old_baks = [p for p in baks[1:] if _old(p, args.days_dbbak * 86400)]
    if old_baks:
        plan.append((f"旧 DB 备份（>{args.days_dbbak:.0f} 天，留最新 1 份）", old_baks,
                     sum(_size(p) for p in old_baks)))

    # ⑧⑨ 数据库
    db = DATA / "store.db"
    db_plan = []
    if db.exists():
        c = sqlite3.connect(str(db))
        try:
            cut_obs = time.time() - args.days_obs * 86400
            n_obs = c.execute("select count(*) from observation where added_ts < ?", (cut_obs,)).fetchone()[0]
            cut_seen = time.time() - args.days_seen * 86400
            n_seen = c.execute("select count(*) from seen where ts < ?", (cut_seen,)).fetchone()[0]
            if n_obs:
                db_plan.append((f"observation 待观察（>{args.days_obs:.0f} 天）", n_obs, "delete from observation where added_ts < ?", (cut_obs,)))
            if n_seen:
                db_plan.append((f"seen 去重台账（>{args.days_seen:.0f} 天）", n_seen, "delete from seen where ts < ?", (cut_seen,)))
        finally:
            c.close()

    # ── 报告 ──
    print("=" * 64)
    print("废数据清单" + ("（将执行删除）" if act else "（dry-run，不删）"))
    print("=" * 64)
    freed = 0
    for desc, files, size in plan:
        total_files += len(files)
        freed += size
        print(f"{desc:32s} {len(files):>5} 项  {size/1024:>9.1f} KB")
        if len(files) <= 6:
            for p in files:
                print(f"    · {p.relative_to(ROOT)}")
    for desc, n, sql, params in db_plan:
        print(f"{desc:32s} {n:>5} 行")
    print("-" * 64)
    print(f"文件合计 {total_files} 项 / {freed/1024/1024:.2f} MB；数据库合计 {sum(x[1] for x in db_plan)} 行")

    if not act:
        print("\n加 --apply 才会真的删。")
        return

    # ── 执行 ──
    for desc, files, _ in plan:
        for p in files:
            if p in PROTECT:
                print(f"  ⛔ 跳过保护项 {p}")
                continue
            try:
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    p.unlink()
            except Exception as e:
                print(f"  ⚠ 删除失败 {p}: {e}")
    if db_plan:
        bak = DATA / f"store.db.bak-{time.strftime('%Y%m%d-%H%M%S')}"
        try:
            shutil.copy2(db, bak)
            print(f"  已备份数据库 → {bak.name}")
        except Exception as e:
            print(f"  ⚠ 备份失败（不删库，跳过数据库清理）: {e}")
            db_plan = []
    for desc, n, sql, params in db_plan:
        c = sqlite3.connect(str(db))
        try:
            c.execute(sql, params)
            c.commit()
            print(f"  ✔ {desc}: 删除 {n} 行")
        finally:
            c.close()
    if db_plan:
        c = sqlite3.connect(str(db))
        try:
            c.execute("VACUUM")
        finally:
            c.close()
        print("  已 VACUUM 压缩数据库")
    print(f"\n完成：释放约 {freed/1024/1024:.2f} MB")


if __name__ == "__main__":
    main()
