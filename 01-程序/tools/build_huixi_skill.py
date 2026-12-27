# -*- coding: utf-8 -*-
"""把「启元智驾线」从生产目录同步成一个可独立部署的 skill。

为什么要这个脚本：`yuqing-monitor` 那个 skill 是**整项目快照**，项目记忆里记着它带来的坑
——「另有 3 份副本互不相通，改代码只改生产那份」。为了避免再手抄第 4 份，
启元 skill 的**代码一律由本脚本从 `02-yuqing-v2/src` 现拷**，不手写第二份。

用法：
  python tools\\build_huixi_skill.py            # 同步代码 + 生成配置模板
  python tools\\build_huixi_skill.py --check    # 只比对，不写（看有没有漂）
  python tools\\build_huixi_skill.py --out D:\\x # 输出到别处

产物：
  <skill>/scripts/src/      7 个 py（闭包：run_huixi + judge + media_lib + yuqing + push + config + paths）
  <skill>/scripts/config/settings.env.example   脱敏模板
  <skill>/scripts/config/settings.env           可直接跑的实配（chmod 600）
  <skill>/scripts/config/{important_media.json,key_media.txt}
  <skill>/scripts/requirements.txt
"""
import argparse
import hashlib
import os
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
ROOT = SRC.parent
SETTINGS = ROOT / "config" / "settings.env"
DEFAULT_OUT = ROOT.parent / ".workbuddy" / "skills" / "huixi-monitor"

# 依赖闭包（别加浏览器线的东西进来：启元线纯 HTTP，不抓原文、不截图）
CODE_FILES = ["run_huixi.py", "judge.py", "media_lib.py", "yuqing.py", "push.py",
              "config.py", "paths.py"]

REQUIREMENTS = """# 启元智驾线运行依赖（Python 3.10+）
# 纯 HTTP + 文件读写：**不需要浏览器、不需要 playwright、不需要 Windows**（Linux 云服务器可直接跑）
requests>=2.31
pycryptodome>=3.20      # 云舆接口 AES 加密
"""

# 配置分组：(标题, [(键, 缺省值, 是否脱敏), ...])
GROUPS = [
    ("云舆（云舆）", [
        ("YUQING_BASE_URL", "https://yuqing.example.com", False),
        ("YUQING_USERNAME", "", False),
        ("YUQING_PASSWORD", "", True),
        ("YUQING_SCHEME_ID", "100003", False),
        ("HTTP_TIMEOUT", "30", False),
    ]),
    ("启元智驾线", [
        ("HUIXI_BRAND", "启元智驾", False),
        ("HUIXI_SCHEME_ID", "100003", False),
        ("HUIXI_WECOM_WEBHOOK_URL", "", False),
        ("HUIXI_KEYWORDS", "启元智驾,顾承远,宋立,韩志远,启元,云枢", False),
        ("HUIXI_FOUNDER_KEYWORDS", "顾承远,宋立,韩志远", False),
        ("HUIXI_BRAND_KEYWORDS", "启元智驾,启元,启元智驾", False),
        ("HUIXI_NEG_SENSITIVITY", "sensitive", False),
        ("HUIXI_FETCH_DAYS", "1", False),
        ("HUIXI_MAX_PAGES", "12", False),
        ("HUIXI_DEDUP_TITLE", "1", False),
        ("HUIXI_SUMMARY_MAX", "60", False),
        ("HUIXI_PUSH_SCOPE", "negative", False),
        ("HUIXI_PUSH_HOURS", "8-21", False),
        ("HUIXI_PUSH_LIMIT", "10", False),
        ("HUIXI_GAP_MIN", "3", False),
        ("HUIXI_GAP_MAX", "6", False),
        ("HUIXI_SHOW_NEG_SRC", "0", False),
        ("HUIXI_NOISE_WORDS", "招募,报名,参会,邀请函,议程,日程,直播预告,直播入口,扫码,"
                              "招聘,诚聘,招商,白皮书下载,免费领取,获奖名单", False),
    ]),
    ("LLM（本地负面补判用；关掉补判也不会报错）", [
        ("LLM_API_KEY", "", True),
        ("LLM_MODEL", "deepseek-chat", False),
        ("LLM_BASE_URL", "https://api.deepseek.com", False),
        ("LLM_TIMEOUT", "90", False),
    ]),
    ("判定 / 推送", [
        ("SEVERE_WORDS", "骗局,诈骗,割韭菜,圈钱,造假,虚假,欺诈,黑心,欺骗,忽悠,智商税,"
                         "垃圾公司,退钱,退费,维权,举报,起诉,爆雷,崩盘,退市,内幕交易,洗钱,"
                         "财务造假,集体诉讼", False),
        ("PUSH_INTERVAL_SECONDS", "3.5", False),
        ("BLOCK_ALERT_AFTER", "2", False),
        ("IMPORTANT_MEDIA_FILE", "config/important_media.json", False),
        ("KEY_MEDIA_FILE", "config/key_media.txt", False),
        ("WECOM_WEBHOOK_URL", "", False),
    ]),
]

GROUP_NOTES = {
    "云舆（云舆）": "# ⚠ 云舆账号曾经锁过云服务器 IP（见 references/云端部署.md）。\n"
                        "#   若云端登录失败，先在云舆后台确认 IP 白名单。",
    "启元智驾线": "# HUIXI_PUSH_SCOPE：all=三类全推 / key=负面+品牌+创始人 / negative=只推负面\n"
                 "# HUIXI_PUSH_HOURS：监测时段（文档口径 8:00–21:00，时段外脚本自动跳过）",
    "LLM（本地负面补判用；关掉补判也不会报错）": "# 云舆情感字段有时会把负面标成中性，本地再用 LLM 补判一道。\n"
                                             "# 不填 API key 也能跑，只是少一道补判。",
}


def md5(p: Path) -> str:
    return hashlib.md5(p.read_bytes()).hexdigest()[:12]


def parse_settings() -> dict:
    d = {}
    if not SETTINGS.exists():
        return d
    for line in SETTINGS.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        v = v.strip()
        if " #" in v:
            v = v.split(" #", 1)[0].strip()
        d[k.strip()] = v
    return d


def build_env_example(cur: dict, masked: bool) -> str:
    out = ["# ══════════════════════════════════════════════════════════",
           "# 启元智驾舆情线 · 配置（由 tools/build_huixi_skill.py 从生产 settings.env 生成）",
           "# 部署后请改：云舆账号密码、企微群 webhook、LLM key",
           "# ══════════════════════════════════════════════════════════",
           ""]
    for title, keys in GROUPS:
        out.append(f"# ── {title} ──────────────────────────────────")
        if title in GROUP_NOTES:
            out.append(GROUP_NOTES[title])
        for k, default, secret in keys:
            # ⚠ 生产的 YUQING_SCHEME_ID 是星核科技的 100001，抄过来会误导；
            #   启元这条线只认 HUIXI_SCHEME_ID，这里跟着它走。
            if k == "YUQING_SCHEME_ID":
                v = cur.get("HUIXI_SCHEME_ID", default)
            elif k == "WECOM_WEBHOOK_URL":
                # ⚠ 生产的这个是星核科技群，抄过来一旦有 fallback 就会串群 → 强制留空
                v = ""
            else:
                v = cur.get(k, default)
            if secret and masked and v:
                v = "CHANGE_ME"
            out.append(f"{k}={v}")
        out.append("")
    return "\n".join(out)


def do_check(out_dir: Path) -> int:
    drift = 0
    dst = out_dir / "scripts" / "src"
    for f in CODE_FILES:
        a, b = SRC / f, dst / f
        if not b.exists():
            print(f"缺失  {f}")
            drift += 1
        elif md5(a) != md5(b):
            print(f"漂了  {f}  (生产 {md5(a)} ≠ skill {md5(b)})")
            drift += 1
    print("─" * 50)
    print("一致" if not drift else f"{drift} 个文件需要同步")
    return 0 if not drift else 1


def main():
    ap = argparse.ArgumentParser(description="同步启元智驾线到 skill")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="skill 输出目录")
    ap.add_argument("--check", action="store_true", help="只比对不写")
    args = ap.parse_args()
    out = Path(args.out)
    if args.check:
        sys.exit(do_check(out))

    reg_dir = out / "scripts" / "src"
    reg_dir.mkdir(parents=True, exist_ok=True)
    (out / "scripts" / "config").mkdir(parents=True, exist_ok=True)
    (out / "scripts" / "data").mkdir(parents=True, exist_ok=True)
    (out / "scripts" / "logs").mkdir(parents=True, exist_ok=True)

    print(f"输出目录：{out}")
    print("─" * 50)
    for f in CODE_FILES:
        src = SRC / f
        if not src.exists():
            print(f"⚠ 生产缺文件，跳过：{f}")
            continue
        (reg_dir / f).write_bytes(src.read_bytes())
        print(f"同步  {f:<16} {md5(src)}")

    cur = parse_settings()
    (out / "scripts" / "config" / "settings.env.example").write_text(
        build_env_example(cur, masked=True), encoding="utf-8")
    real = out / "scripts" / "config" / "settings.env"
    real.write_text(build_env_example(cur, masked=False), encoding="utf-8")
    try:
        os.chmod(real, 0o600)
    except Exception:
        pass
    print("生成  config/settings.env.example  +  config/settings.env(600)")

    for f in ("important_media.json", "key_media.txt"):
        s = ROOT / "config" / f
        if s.exists():
            (out / "scripts" / "config" / f).write_bytes(s.read_bytes())
            print(f"同步  config/{f}")

    (out / "scripts" / "requirements.txt").write_text(REQUIREMENTS, encoding="utf-8")
    print("生成  requirements.txt")
    print("─" * 50)
    print("完成。下一步：python skills/huixi-monitor/scripts/src/run_huixi.py --dry --limit 3")


if __name__ == "__main__":
    main()
