# scripts/ —— 启元智驾线可执行目录

**所有命令都在本目录下执行**（`config/`、`data/`、`logs/` 都相对这里）。

```bash
pip install -r requirements.txt      # 只有 requests + pycryptodome

python src/run_huixi.py --dry        # 干跑：只打印会推什么
python src/run_huixi.py              # 真跑：推企微
python src/run_huixi.py --days 3 --limit 20
python src/run_huixi.py --force      # 忽略 8-21 点时段（仅调试）
```

| 目录/文件 | 说明 |
|---|---|
| `src/run_huixi.py` | 唯一入口 |
| `src/` 其余 py | 依赖闭包（云舆客户端 / 判定 / 推送 / 配置 / 路径） |
| `config/settings.env` | 配置（`.example` 为脱敏模板） |
| `data/huixi_seen.json` | 去重台账，**运行后自动生成，不要删** |
| `logs/run_huixi.log` | 每轮日志 |

⚠ **代码不要手改**。这 7 个 py 是由生产目录 `02-yuqing-v2/tools/build_huixi_skill.py` 同步过来的，
手改会跟生产漂移。要改就改生产那份，然后重新同步：

```bash
python <生产目录>/tools/build_huixi_skill.py          # 同步
python <生产目录>/tools/build_huixi_skill.py --check  # 只比对，看有没有漂
```
