#!/usr/bin/env bash
# 启元智驾舆情线 · Linux 一键装机
#
#   sudo bash deploy/install.sh
#   APP_DIR=/srv/huixi sudo -E bash deploy/install.sh      # 装到别的目录
#
# 做四件事：装 python3-venv / 设时区 Asia/Shanghai / 建 .venv 装依赖 / 建 data、logs 目录
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/huixi}"
PY="${PYTHON_BIN:-python3}"
PIP_MIRROR="${PIP_MIRROR:-https://mirrors.aliyun.com/pypi/simple/}"

echo "==> 目标目录：$APP_DIR"

if [ "$(id -u)" -ne 0 ]; then
  echo "请用 sudo 运行：sudo bash deploy/install.sh" >&2
  exit 1
fi

# ── 1. 系统依赖 ────────────────────────────────────────────────
if command -v apt-get >/dev/null 2>&1; then
  apt-get update -qq
  apt-get install -y -qq python3 python3-venv python3-pip tzdata ca-certificates
elif command -v yum >/dev/null 2>&1; then
  yum install -y -q python3 python3-pip tzdata ca-certificates
else
  echo "未识别的包管理器，请手动装 python3 + venv + tzdata" >&2
fi

# ── 2. 时区（cron 按本地时间，错了会错点）──────────────────────
ln -sf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime || true
echo "Asia/Shanghai" > /etc/timezone 2>/dev/null || true
echo "==> 时区：$(date +'%Y-%m-%d %H:%M:%S %Z')"

# ── 3. venv + 依赖 ────────────────────────────────────────────
cd "$APP_DIR"
if [ ! -d .venv ]; then
  "$PY" -m venv .venv
fi
./.venv/bin/pip install -q --upgrade pip -i "$PIP_MIRROR"
./.venv/bin/pip install -q -r scripts/requirements.txt -i "$PIP_MIRROR"

# ── 4. 目录 + 权限 ────────────────────────────────────────────
mkdir -p scripts/data scripts/logs scripts/out
touch scripts/data/.keep scripts/logs/.keep
chmod 600 scripts/config/settings.env 2>/dev/null || true

echo
echo "==> 装好了。接下来："
echo "    1) 改配置：  nano $APP_DIR/scripts/config/settings.env"
echo "       （YUQING_USERNAME / YUQING_PASSWORD / HUIXI_WECOM_WEBHOOK_URL 必填）"
echo "    2) 干跑验证：cd $APP_DIR/scripts && $APP_DIR/.venv/bin/python src/run_huixi.py --dry --limit 3"
echo "    3) 挂定时：  crontab -e  ← 贴 deploy/crontab.example 里那行"
echo
echo "⚠ 云舆可能锁云服务器 IP。第 2 步若报「云舆登录失败」，先去云舆后台加 IP 白名单，别反复重试。"
