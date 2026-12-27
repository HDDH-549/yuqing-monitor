---
name: huixi-monitor
description: 启元智驾舆情监测线（独立版）。从云舆（云舆）拉「启元智驾」方案的全平台数据，按【品牌动态】/【创始人动态】/【行业动态】三类归档并标注中性/负面，经企业微信机器人推纯文字通报——不抓原文、不抓评论、不截图、不出证据图。当用户提到启元、启元智驾、启元舆情、启元播报、跑一下启元、启元今天有什么、启元的负面、顾承远/宋立/韩志远相关报道、部署启元线到服务器时，使用本技能。也用于该线的配置调参、去重台账体检、云端 crontab 部署。
compatibility: 纯 HTTP + 文件读写，Windows / Linux 均可，无需浏览器。
---

# 启元智驾舆情线（独立版）

一句话：**云舆给数据 → 三分类 + 标中性/负面 → 企微推文字通报**。这条线跟星核科技/知源那套「抓原文 + 抓评论 + 红框证据图」完全不同，**不碰浏览器**。

## 何时使用

- 手动跑一轮启元播报（或干跑看会推什么）
- 调启元线的参数（时段、单轮上限、推送范围、关键词、概述长度）
- 体检去重台账、翻历史推送
- 把这条线部署到云服务器（crontab）
- 用户问「启元今天有什么」「启元有负面吗」

## 环境准备

1. **Python 3.10+**，只需两个包：`requests`、`pycryptodome`。
   ```bash
   cd scripts && pip install -r requirements.txt
   ```
   **不需要** playwright / 不需要浏览器 / 不需要 Windows。
2. **配置**：`scripts/config/settings.env`（仓库里已带一份可用配置；换机器时改这三项即可）
   - `YUQING_USERNAME` / `YUQING_PASSWORD` —— 云舆账号
   - `HUIXI_WECOM_WEBHOOK_URL` —— 企微群机器人
   - `LLM_API_KEY` —— 可选，只用于本地负面补判
3. **所有命令都在 `scripts/` 目录下执行**（`config/`、`data/`、`logs/` 都相对它）。

## 目录

| 路径 | 用途 |
|---|---|
| `scripts/src/run_huixi.py` | **唯一入口**：取数 → 去重 → 三分类 → 标中性/负面 → 出模板 → 推企微 |
| `scripts/src/` 其余 6 个 py | 依赖闭包：`yuqing.py`（云舆客户端）、`judge.py`（严重词 + LLM 负面判定）、`push.py`（企微推送/路由）、`media_lib.py`（媒体名单）、`config.py`、`paths.py` |
| `scripts/config/settings.env` | 唯一配置文件（`.example` 是脱敏模板） |
| `scripts/data/huixi_seen.json` | **去重台账**（已推过的 URL + 同题指纹，留 30 天）。**不可清空**，清了会重推 |
| `scripts/logs/` | `run_huixi.log` 每轮日志 |
| `references/` | 需求文档原文、口径细则、云端部署手册 |
| `deploy/` | Linux 云服务器安装脚本 + crontab 模板 |

## 常用命令（都在 `scripts/` 下）

| 场景 | 命令 |
|---|---|
| 正常跑一轮（推企微） | `python src/run_huixi.py` |
| 干跑（只打印，不推、不记账） | `python src/run_huixi.py --dry` |
| 看近 3 天、最多 20 条 | `python src/run_huixi.py --days 3 --limit 20` |
| 忽略 8–21 点时段限制（仅调试） | `python src/run_huixi.py --force` |
| 同步代码到本 skill（防漂移） | `python ../../02-yuqing-v2/tools/build_huixi_skill.py`（或 `--check` 只比对） |

## 口径（详见 `references/口径.md`）

- **三分类**：标题命中创始人姓名 →【创始人动态】；标题或摘要命中品牌词 →【品牌动态】；都不中 →【行业动态】。
- **中性 / 负面**：云舆标负面 **或** 本地判出负面 →「负面」，否则「中性」。这条线**中性也报**。
- **模板**（首行类别标注，空一行，6 字段固定顺序）：
  ```
  【品牌动态】中性

  标题：……
  链接：……
  概述：……
  发布日期：2026年10月29日
  发布平台：微信
  发布人：独角兽早知道
  ```
- **监测时段** 08:00–21:00（`HUIXI_PUSH_HOURS`），时段外脚本自己跳过，**不要用 `--force` 绕过**。
- **去重**：URL + 同题指纹（会剥掉「 - 富途牛牛」这类平台后缀），同一条只推一次。
- **单轮上限** `HUIXI_PUSH_LIMIT`（默认 10），防刷屏/防限流。

## 硬约束（踩过的坑）

- ⛔ **不要清 `scripts/data/`**——去重台账不可再生，清了会重复推送同一批稿子。
- ⛔ **同一时间只能有一处在跑**（本机 + 云服务器同时开 = 双推同一个群）。迁到云端后，必须停掉本机那条定时任务。
- ⛔ **不截图、不出证据图、不抓原文/评论**。这条线是纯情报播报，需求方明确「不要求截图」。
- ⚠ **云舆曾经锁过云服务器的 IP**（见 `references/云端部署.md`）。云端登录失败先查云舆后台 IP 白名单，别反复重试把账号锁掉。
- ⚠ **云舆方案的负面字段不可全信**：会把负面标成中性。所以本地还有一道 LLM 补判（`HUIXI_NEG_SENSITIVITY`），不填 LLM key 也能跑，只是少这道兜底。
- ⚠ **关键词不全会导致漏报**：云舆方案里若只配了品牌词，【创始人动态】会长期为 0、独立报道创始人时漏采。此项只能去云舆后台补，本 skill 改不了。

## 云端部署

见 `deploy/install.sh` 与 `references/云端部署.md`。核心就三步：传目录 → `install.sh` → 把 `deploy/crontab.example` 那行 `0 * * * *` 贴进 `crontab -e`。
