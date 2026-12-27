# 舆情监测与通报系统（yuqing-v2）

> 从舆情平台的线索出发，进原文页抓**真实互动与评论**，按规则 + LLM 判定是否负面，生成通报文案与**红框评论证据图**，推送企业微信群。
> 支持定时线（7×24 无人值守）与主动线（群里丢一个链接，按模板出稿）。

这是一份真实在跑的工程快照（2026-11-09），**已做脱敏**：品牌方 / 人物 / 供应商均为化名（星核科技、知源、启元智驾、云舆），凭据为占位符，本机路径为 `C:\Users\YourName`。
想让它真的跑起来，请按下面「三、要填写 / 要替换的东西」逐项改完。更细的说明见 [`00-先读我.md`](00-先读我.md)。

---

## 一、能力一览

| 能力 | 说明 |
|---|---|
| 多平台采集适配器 | 微博 / 抖音 / 快手 / 小红书 / 微信公众号 / 视频号（`src/collectors/`）；视频号与公众号走微信桌面端可达性树（UIA） |
| 站内搜索线 | 微博、小红书、微信「搜一搜」不依赖舆情平台，浏览器内按关键词搜索 + 翻页 + 时间窗过滤 |
| 判定引擎 | 门槛词、严重负面词、媒体分级名单、品牌相关性闸门、时间闸门；平台标「中性」的条目可二次交 LLM 重判 |
| 证据图 | 打开原帖定位评论，按 DOM 画红框截图，随通报推送 |
| 企微推送 | 群机器人 webhook（文字 + base64 图片）；企微智能机器人长连接（被 @ 后把链接转成模板） |
| 控制台 | `panel/` 零构建单页控制台（原生 JS），改口径配置、看状态、触发主动线 |
| 运维工具 | 登录态自检、风控退避/熔断、单浏览器互斥锁、看门狗保活 |

## 二、工作流

```
舆情平台 API（云舆）          站内搜索（微博/小红书/微信）
        │                              │
        └──────────┬───────────────────┘
                   ▼
        候选条目（标题/摘要/平台/情感标签）
                   ▼
     门槛 + 相关性 + 时间窗 + 名单分级  ──► 丢弃 / 待观察队列
                   ▼
     打开发帖页：真实互动量 + 评论区（Playwright / UIA）
                   ▼
     规则判定 或 LLM 复核 ──► 负面结论
                   ▼
     红框评论证据图 + 文案模板（口径见 04-文档/总纲.md）
                   ▼
        企业微信群机器人 / 智能机器人
```

## 三、要填写 / 要替换的东西

### 3.1 凭据占位符（打开 `02-配置/settings.env` 改）

| 配置键 | 现在的占位值 | 要填什么 | 去哪拿 |
|---|---|---|---|
| `YUQING_USERNAME` | `13800138000` | 舆情平台登录账号（手机号） | 你开通的平台账号 |
| `YUQING_PASSWORD` | `CHANGE_ME` | 登录密码 | 同上 |
| `YUQING_AES_KEY` / `YUQING_AES_IV` / `YUQING_API_SECRET` | `CHANGE_ME` | 平台接口的 AES-CBC 密钥、IV、签名 secret（源码只从配置读） | 向平台服务商索取（接入文档/客服） |
| `YUQING_SCHEME_ID` / `HUIXI_SCHEME_ID` | `100001` / `100003` | 平台后台的监测方案 ID（每条品牌线一个） | 平台后台 → 方案管理 |
| `LLM_API_KEY` | `sk-your-deepseek-api-key` | DeepSeek（或任意 OpenAI 兼容）API Key | platform.deepseek.com → API Keys |
| `WECOM_WEBHOOK_URL`、`ZHIPU_WECOM_WEBHOOK_URL`、`WX_ZHIPU_WECOM_WEBHOOK_URL`、`HUIXI_WECOM_WEBHOOK_URL` | `…?key=your-webhook-key` | 4 个企微群机器人 webhook（各品牌线一个群） | 企微群 → 群机器人 → 添加并复制 webhook 地址 |
| `AIBOT_BOT_ID` / `AIBOT_SECRET` | `your-bot-id` / `your-bot-secret` | 企微智能机器人长连接凭证（只跑定时线不用，可保持 `AIBOT_ENABLED=0`） | 企微管理后台 → 智能机器人 → API 模式 |
| `EDGE_PROFILE_DIR` / `XHS_PROFILE_DIR` | `C:\Users\YourName\WorkBuddy\yuqing\_ref\...` | 浏览器登录态档案目录，改成自己机器上的路径（首次为空，登录后生成） | 自己定 |

> `05-skill/huixi-monitor/scripts/config/settings.env` 是单品牌独立包的自带配置（含 `HUIXI_WECOM_WEBHOOK_URL`、`LLM_API_KEY` 等），单独部署它时才需要改；值同样是占位符。

### 3.2 化名词表（要监测自己的品牌，就全局替换它们）

仓库里所有业务配置、文档、注释里的品牌与人名都是化名，**直接跑只会去搜「星核科技」**。改成你要监测的对象即可（`settings.env` 和文档多处都有，用编辑器全局替换）：

| 化名 | 原本是什么 | 常见变体 |
|---|---|---|
| 星核科技 / 星核 | 品牌方 A | `星核面试`、`starcube`、`沈国栋`、`林晓`、股票代码 `000000` |
| 知源 / 知源AI | 品牌方 B | `ZGen`、`qcode`、`方启明`、股票代码 `00000` |
| 启元智驾 / 启元 | 品牌方 C | `顾承远`、`宋立`、`韩志远`、`云枢` |
| 云舆 | 舆情平台名称 | 服务商域名已改成 `example.com`（`YUQING_BASE_URL` 要改回真实平台地址） |

热点词表还要顺手改：`TARGET_KEYWORD`、`ZHIPU_TARGET_KEYWORD`、`BRAND_RELEVANCE_KEYWORDS`、`ZHIPU_RELEVANCE_KEYWORDS`、`OTHERS_BRAND_KEYWORDS`、`XHS_KEYWORDS_*`、`WX_KEYWORDS_*`、`WEIBO_SEARCH_KEYWORDS`、`HUIXI_KEYWORDS`、`XHS_EXCLUDE_*`（噪声词），以及 `02-配置/important_media.json`、`key_media.txt` 里的媒体/账号名单。

### 3.3 本机路径（按你的机器改）

- `02-配置/settings.env` 里的 `EDGE_PROFILE_DIR`、`XHS_PROFILE_DIR`
- `01-程序/启动*.bat` / `.vbs` 里的 `C:\Users\YourName\...` 与 Python 解释器路径

## 四、快速开始

环境：Windows 10/11（微信线依赖 UIA；微博/小红书线用本机 Edge），Python 3.10+。

快照目录不是可直接运行的形态——`src/paths.py` 约定「项目根」下有 `src/`、`config/`、`data/`、`logs/`、`out/`。把 `01-程序/` 当作项目根，摆一下即可（快照里 `02-配置`≈`config`，`03-台账`≈`data`）：

```powershell
cd 舆情系统沉淀-20261109\01-程序

# 1) 依赖
python -m pip install -r requirements.txt
#   浏览器内核：本机用系统 Edge 即可；Linux 才需要 python -m playwright install chromium

# 2) 目录就位：config/ 放配置（运行会自动建 data/ logs/ out/）
mkdir config
copy ..\02-配置\settings.env config\
copy ..\02-配置\important_media.json config\
copy ..\02-配置\key_media.txt config\

# 3) 按「三」把 settings.env 里的占位符 / 化名改成自己的
#    （改完先烟测：配置加载 + 平台登录 + 列表拉取；不推送、不开浏览器）
python tools\smoke_yuqing.py

# 4) 首次登录：弹出浏览器窗口手动登各平台，登录态落到 EDGE_PROFILE_DIR
python tools\login_xhs.py

# 5) 干跑一轮（只跑不推）
python src\run_stream.py --hosts others --lock stream --limit 5 --gap 4,9 --dry

# 6) 正式跑主线
python src\run_stream.py --hosts others --lock stream --limit 15 --gap 5,10
```

其他入口：`src\run_xhs.py`（小红书线）、`src\run_huixi.py`（第三品牌线）、`src\run_wechat.py`（微信线）、`src\aibot_server.py`（智能机器人长连接）、`tools\panel_server.py`（控制台，`启动控制台.bat` 会开 `http://127.0.0.1:8848/`）、`tools\check_sessions.py`（登录态自检）。
定时任务样例见 `05-skill/huixi-monitor/deploy/crontab.example` / `install.sh`；排障见 `04-文档/运维手册.md`。

## 五、目录结构

```
舆情系统沉淀-20261109/
├── README.md                 ← 本文件
├── 00-先读我.md              ← 快照说明 + 恢复步骤 + 脱敏说明
├── 01-程序/
│   ├── src/                  ← 核心包（采集 collectors/、判定 judge.py、证据 evidence.py、推送 push.py、去重 store.py、浏览器 browser.py/lock.py、aibot_*.py）
│   ├── tools/                ← 运维与探测脚本
│   ├── panel/                ← 控制台前端（纯静态）
│   └── requirements.txt / 启动*.bat
├── 02-配置/                  ← settings.env（唯一配置文件）、important_media.json、key_media.txt
├── 03-台账/                  ← 运行时数据（去重、缓存、会话状态；原始数据已清空为占位）
├── 04-文档/                  ← 总纲（口径权威）、运维手册、交接文档、历史存档
└── 05-skill/huixi-monitor/   ← 单品牌独立部署包（可单独上 Linux 云服务器）
```

## 六、文档

| 文档 | 内容 |
|---|---|
| [`00-先读我.md`](00-先读我.md) | 快照说明、各目录作用、恢复到新机器的步骤、脱敏说明 |
| `04-文档/总纲.md` | **业务口径唯一权威**：线路表、门槛、判定档位、通报模板 |
| `04-文档/运维手册.md` | 日常运维、常见故障处置 |
| `04-文档/主动线-操作手册.md` | 企微智能机器人（链接→模板）的使用与排查 |
| `04-文档/问题清单.md` | 已知问题与处理记录 |
| `05-skill/huixi-monitor/SKILL.md` | 单品牌独立 skill 的维护者说明（含云端部署） |

## 七、说明与限制

- 仅面向**公开可见内容**（帖子正文、公开评论、公开互动量）的监测与留档；抓取节奏带随机间隔、风控退避与熔断，请遵守目标平台条款与当地法规。
- 微信 / 视频号线强依赖 Windows 桌面端可达性树，窗口尺寸、分辨率变化后坐标需重新标定（`tools/calib_nav.py`）。
- 账号登录态会过期（小红书设备超限、微信掉登录等），需人工重新扫码；`tools/check_sessions.py` 可自检。
- 本快照不含证据图（`out/`）、日志（`logs/`）与浏览器登录档案；`03-台账/` 原始业务数据已清空为占位，首次运行自动重建。
- 文档保留了一个真实项目迭代出来的决策与踩坑记录，部分内容带时效性（如平台改版前的选择器）。

## 八、许可

仅作技术交流与学习参考，未指定开源许可证（默认保留所有权利）。引用或二次分发前请先联系作者。
