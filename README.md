# TokenTrack · 全球 LLM Token 消耗追踪

每小时采集 OpenRouter 公开的 Token 用量统计，存入 SQLite，并生成一个静态 ECharts 仪表盘（可部署到 GitHub Pages）。

> [!IMPORTANT]
> OpenRouter 只是全球 LLM 流量的一部分（不含 OpenAI / Anthropic / Google 直连 API、ChatGPT 等产品内流量）。
> 本项目把它当作**全球趋势的代理指标**，不是全球绝对总量。

## 数据来源

1. **官方 Data API（按天历史，2025-01-01 起）**
   - `GET https://openrouter.ai/api/v1/datasets/rankings-daily`（CC BY 4.0，需要 `OPENROUTER_API_KEY`，不消耗余额）。
   - 返回每日 Top 50 模型及 `"other"` 的精确总 token，用于完整日级趋势与**按厂商（OpenAI / Anthropic / Google / DeepSeek 等）拆解**。
2. **前端公开接口**（与 <https://openrouter.ai/rankings> 浏览器端同源，无正式文档，解析器会校验结构并在变化时报错 `SourceError`）：

| 接口 | 内容 | 用途 |
| --- | --- | --- |
| `stats/rankings/models?view=day` | 所有模型**过去 24 小时**的 token / 请求数，上游每小时更新 | 小时快照（核心数据） |
| `stats/rankings/open-closed` | 近 52 周，开源 / 闭源模型每周 token | 一年的周趋势 |
| `stats/rankings/model-rankings-chart` | 近 53 周，每周 top 9 模型 + Others | 按模型的周趋势 |

### 指标口径

- **小时图**：每个点 = 截至该小时的**滚动 24 小时总量**。上游只提供滚动窗口，无法精确还原单个小时的用量，所以这里不伪造"每小时用量"。
- **日图**：已完成日期优先使用官方 `rankings-daily` 精确日汇总；当天未结束时取最新滚动 24h 快照并标为浅色"不完整"（无 `rankings-daily` 数据时回退至每天 `23:00 UTC` 快照）。
- **周图**：直接使用 OpenRouter 自己的周汇总。

## 项目结构

```
collector/
  sources.py   # 拉取 + 校验上游 JSON
  db.py        # SQLite schema 与写入（每个快照保留 top 25 模型 + 其他）
  collect.py   # CLI：采集一次
  export.py    # CLI：SQLite -> site/data/dashboard.json
site/          # 静态页面（index.html + app.js + style.css，ECharts 走 CDN）
data/tokentrack.db
tests/
.github/workflows/collect.yml   # 每小时采集 + 提交数据 + 部署 Pages
```

只依赖 Python 标准库（3.10+）。

## 本地运行

```powershell
# 配置 API Key（写入 .env，已被 .gitignore 忽略；用于官方按日历史数据）
# OPENROUTER_API_KEY=sk-or-v1-...

python -m collector.collect --backfill   # 首次回填 2025-01-01 至今的日级历史 + 最新小时/周数据
python -m collector.collect              # 常规增量采集（小时快照 + 周数据 + 最近日数据）
python -m collector.export               # 生成 site/data/dashboard.json
python -m http.server 8000 --directory site   # 打开 http://localhost:8000
python -m unittest discover -s tests          # 运行测试
```

### 本地定时采集（Windows 任务计划程序）

```powershell
schtasks /Create /TN TokenTrack /SC HOURLY /MO 1 /ST 00:12 /TR "cmd /c cd /d C:\codes\Personal\TokenTrack && python -m collector.collect && python -m collector.export"
```

## 部署到 GitHub Pages（推荐）

1. 把仓库推到 GitHub，默认分支为 `main`。
2. 在仓库 **Settings → Secrets and variables → Actions** 中添加 Secret：`OPENROUTER_API_KEY`（用于每日增量采集 `rankings-daily`）。
3. 仓库 **Settings → Pages → Source** 选 **GitHub Actions**。
4. `collect` workflow 会在每小时第 12 分钟运行：采集 → 导出 → 测试 → 提交 `data/` → 部署 `site/`。也可以在 Actions 页面手动触发。

> [!NOTE]
> GitHub 的定时任务可能延迟，偶尔会跳过某次运行；漏掉的小时在图上显示为断点。
> 数据库每小时约增加 26 行，一年大约 10 MB 量级。
