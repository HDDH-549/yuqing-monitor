# yuqing-v2 · 舆情监测（重写版）

> 建库时间：2026-09-14 ｜ 状态：**在建**（骨架已就绪）
> 旧版（`_ref/` + `project/new-yuqing-agent`，规则书 v3.12）**只作参考，不再修改**。
> 本目录是**全新实现的唯一代码源**；设定以 `docs/总纲.md` 为准（2026-09-24 由原《规则书 v4.0.58》+《任务书 v4.0》精炼合并；两份原件已归档到 `docs/历史存档/`）。

## 一句话

云舆（云舆）给「正文 + 原文地址」→ 我们进原文页抓**真实互动量 + 评论区** → 按规则筛出要通报的 → 企微推「文字模板 + 红框评论证据图」。

## 与旧版的差异（为什么重写）

| 项 | 旧版 | 新版 |
|---|---|---|
| 代码组织 | `_ref/` 下 137 个脚本混放，98 个是一次性 probe | `src/` 单一包，入口只留 2~3 个 |
| 抓取量 | 「名单命中就抓」→ 大量中性稿也在抓，慢、易触发滑块 | **只抓云舆=负面 + 名单内中性**（见总纲 §三）；**核心平台（微博/抖音/快手）另加「中性池本地重判」**（§2.3，2026-09-16） |
| 情感标签 | 只看云舆 `newsEmotion` | 云舆标签为准；**核心平台（微博/抖音/快手）标「中性」的本地 LLM 重判一遍**（§2.3，云舆把「股价跌 63%」类大量标成中性） |
| 内容来源 | 只走云舆 | 星核：主线/抖音/快手走云舆；**微博改走 s.weibo.com 站内搜索**（§2.4，2026-09-16）；小红书一直走站内搜索 |
| 时效 | 只看云舆 3 天窗 | **帖子 >7 天不推、评论 >3 天不算负面**，一律用**平台自己的时间**（云舆 posttime 是入库时间、不可信，§2.5） |
| 平台筛选 | 服务端只粗筛 `video,weibo`（漏头条号/论坛） | **服务端全平台（`total`）+ 本地白/黑名单**（2026-09-16 修正） |
| 浏览器 | 多份 profile 混用 | **单份 `edge_profile`**，进程互斥，抢占式（见 §互斥） |
| 配置 | settings.env 夹带假配置（`YUQING_API_URL=your-...`） | 只留真配置，删干净 |
| VLM | tiered 模式会另开浏览器重复抓 | **不用 VLM**（互动/评论全走接口或 DOM，红框靠 DOM 定位） |

## 目录

```
yuqing-v2/
├─ README.md              ← 本文件
├─ config/
│  ├─ settings.env        ← 全部配置（唯一配置文件）
│  ├─ important_media.json← 重要媒体库 238 条（TOP1/TOP2/TOP3/账号）
│  └─ 重要媒体库.csv
├─ docs/总纲.md            ← 唯一权威设定源（v1.0，2026-09-24 合并规则书+任务书）
├─ docs/历史存档/          ← 旧《规则书 v4.0.58》《任务书 v4.0》（只作历史参考）
├─ src/                   ← 代码（全部 import 走这里）
│  ├─ paths.py            ← 目录常量 + sys.path 自举
│  ├─ config.py           ← settings.env 加载
│  ├─ yuqing.py           ← 云舆 API（登录/签名/列表/评论额度探针）
│  ├─ browser.py          ← Edge 持久上下文单例 + 风控/登录失效检测
│  ├─ lock.py             ← 单浏览器进程互斥（抢占式：xhs > weibo > stream）
│  ├─ media_lib.py        ← 重要媒体库分级 + 财经平台判定
│  ├─ judge.py            ← 门槛/严重词/名单/待观察队列判定
│  ├─ collectors/         ← 各平台「抓互动+评论」适配器
│  │  ├─ base.py  registry.py  weibo.py  douyin.py  kuaishou.py  xhs.py
│  ├─ evidence.py         ← 红框评论证据图
│  ├─ push.py             ← 企微推送（文字 + base64 图片）
│  ├─ store.py            ← 去重表 + 待观察队列（sqlite）
│  ├─ run_stream.py       ← 云舆线入口（主线 / 抖音 / 快手 / 微博）
│  └─ run_xhs.py          ← 小红书线入口
├─ data/                  ← sqlite、去重 json（运行时生成）
├─ logs/                  ← 运行日志
├─ out/                   ← 证据图等产物
└─ tools/                 ← 一次性探测脚本（探完即删，不进主流程）
```

## 运行

```powershell
# 首次：登录（弹出 Edge 窗口，手动登录 抖音/快手/微博/小红书，登完关窗）
python src\login_window.py

# 主线＝舆情系统（其它平台/网站兜底），建议 cron 每小时整点 00 分
python src\run_stream.py --hosts others --lock stream --limit 15 --gap 5,10

# 支线·抖音 / 快手 / 微博（各一条独立 cron，建议每小时 15 / 30 / 45 分，各自错开）
python src\run_stream.py --hosts douyin   --lock douyin   --limit 15 --gap 5,10 --jitter 5
python src\run_stream.py --hosts kuaishou --lock kuaishou --limit 15 --gap 5,10 --jitter 5
python src\run_stream.py --hosts weibo    --lock weibo    --limit 30 --gap 4,9  --jitter 5

# 小红书线（站内搜索，脱离云舆）——一次跑「知源 + 星核科技」两品牌，建议 cron 每 2 小时 + 抖动
python src\run_xhs.py --limit 0 --gap 10,20 --jitter 30

# 加 --dry 只跑不推
```

## 硬约束（踩过的坑）

1. **同一个 `edge_profile` 同时只能有一个 Edge 进程**，否则抢 `SingletonLock` → 浏览器无声挂死。所有入口先取 `lock.py` 的锁。
2. **EasyClaw 自带 python 是 `._pth` 隔离模式**：脚本目录不进 `sys.path`。入口脚本必须 `sys.path.insert(0, <src>)`（`paths.py` 已封装）。
3. **抖音/快手 cookie 是会话级**（内存 cookie），强杀 Edge 会丢登录态 → 登录窗口用完要**优雅关闭**（`ctx.close()`）。
4. **企微群机器人发图**：`msgtype=image` + `image.base64` + `image.md5`，**不能用 upload_media**（报 40004）。
5. **LLM 一律 `deepseek-chat`**（`deepseek-v4-flash` 是思考模型，`content` 为空）。
6. 云舆 `simNum` / `news_*_count` **恒为 0**，互动量只能自己抓。

## 部署到云服务器

打包与部署说明见 **`deploy/DEPLOY.md`**（含 systemd/crontab 模板、跨系统登录态注意事项）。
打新包： `powershell -File tools\build_deploy_zip.ps1`
