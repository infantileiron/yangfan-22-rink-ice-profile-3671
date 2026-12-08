# 霜梧冰场·夜班刮冰区段复核

把双测头冰面网格的有符号高差转成高点刮冰、低洼补冰和重测交接单。

霜梧社区冰场夜班整冰组 · 8 人，轮值维护一块训练冰面。末场训练结束后，测量员沿板墙基准线走双测头测量车，按条带和格号记下两路高差。班组在电子表格圈出高点，再逐格检查能否合并为一条刮冰区段。

- 高差同时有正值和负值，规则性积冰使正尾很长，原始值的标准差容易被少数高点放大。
- 两路读数严重不一致的格子会被平均值掩盖，临近的低洼也容易被混进长刮程。
- 候选点、重测点和已经签发的区段共用一份表，交接时需要重新拼接可以下发的连续格。

**上游** 导入同一基准标高下的三轮历史拟合、两轮独立留出和今夜待排测次。每行记录条带、沿行进方向的格号和双测头带符号高差。

**下游** 复核员按建议选中样点签发，模拟整冰班组消费按连续格合并的已签刮程和三类复核名单。

## 业务接口

| 模块 | 接口 |
|---|---|
| 双测头冰面网格 | `GET /api/datasets` 查询，`POST /api/datasets` 按内容哈希登记 CSV |
| 刮冰排程单 | `POST /api/runs` 提交异步计算，`GET /api/runs/{id}` 读取状态、结果和指标 |
| 条带测格建议 | `GET /api/domain/scraper-shift/{run_id}` 提供下游结构化数据，`GET /api/runs/{id}/csv` 导出明细 |
| 整冰交接 | `POST /api/runs/{id}/review` 复核签发，`GET /api/runs/{id}/handoff.csv` 导出已签发项目 |
| 审计 | `GET /api/audit` 读取导入、计算、签发、退回记录 |

## 模型与输入

**仅训练测次拟合 Yeo–Johnson，并按连续网格规划刮程**

先隔离两测头高差之差大于 0.25 mm 的不一致格。用三轮可信历史双测值均值拟合 Yeo–Johnson 最大似然幂参数及变换空间均值、尺度，用独立测次比较原始和变换后的留出偏度。可信待排点同时超过正向标准化阈值和 0.35 mm 高差才建议刮冰；达到 -0.55 mm 的低洼独立分流，无法以平均值代替实地复核。按同测次、同条带和相邻整数格合并刮程；每段签发只覆盖被勾选的格。

| CSV 字段 | 含义 | 格式 |
|---|---|---|
| `sample_id` | 测格流水号 | text |
| `split` | 测次用途 | 拟合 / 留出 / 待排程 |
| `scan_id` | 测次编号 | text |
| `strip` | 条带 | 东侧 / 中线 / 西侧 |
| `cell` | 沿条带格号 | 1–120 |
| `delta_mm` | 主测头高差（mm） | -15–15 |
| `repeat_mm` | 副测头高差（mm） | -15–15 |

运行参数 `scrape_z` 默认 1.55，范围 0.25–4。可信测量平均高差至少 0.35 mm，且在训练变换尺度上的正向分数达到阈值，才进入模拟刮程。

数据不足或输入口径不成立时，任务返回 `failed` 及诊断信息。演示使用固定种子；可用数据版本 SHA-256、运行参数与依赖版本复现。

## 启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl -fsS http://127.0.0.1:19501/healthz
```

API `http://127.0.0.1:19501`，OpenAPI 入口 `/docs`，数据库端口 `18001`（loopback）。
网关、FastAPI、计算 worker、MySQL 8、Redis 均由 Compose 管理。SQLAlchemy 负责持久化，scikit-learn/NumPy 与 SciPy 用于计算。

默认演示账号的邮箱为 `analyst@demo.local`、`reviewer@demo.local` 和 `viewer@demo.local`，统一密码 `Yangfan-demo-2026`。

| 角色 | 权限 |
|---|---|
| 分析员 `analyst` | 导入 CSV、提交计算、读取结果与导出 |
| 复核员 `reviewer` | 检查业务结果、签发或退回复核 |
| 观察员 `viewer` | 读取数据、计算、交接与审计 |

```bash
curl -fsS http://127.0.0.1:19501/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"analyst@demo.local","password":"Yangfan-demo-2026"}'
```

携带返回的 `token`，以 `Authorization: Bearer <token>` 访问业务接口。

## 演示班次

种子数据 `霜梧_训练冰场夜班双测_2026-11-29.csv` 的文件可从数据版本接口导出。

1. 21:10 末场离冰，夜班长导出霜梧_训练冰场夜班双测_2026-11-29.csv。
2. 21:18 分析员按测次号确认 144 个拟合格、96 个独立留出格和 15 个今晚待排格。
3. 21:24 使用 1.55 的变换阈值提交夜班排程。
4. 21:27 核对东侧 2、3 两格合为一段，5 格前的 4 格低洼保留为间隔。
5. 21:31 把中线 2 格的双测头偏差交回测量员，领取东侧低洼补冰单。
6. 21:36 复核员勾选东侧 2、3 两格，签发后在同一刮程端点核对已签范围。

## 维护

- 在容器内重播 seed，执行 `docker compose exec -T backend python -m scripts.seed_demo`。同内容只登记一次。
- 本地开发可安装 `backend/requirements.txt`，进入 `backend/` 后为 API 与 worker 设置相同的数据库和 Redis 连接，再分别运行 `uvicorn src.main:app` 和 `python -m src.worker`。
- `backend/src/business` 存放数据生成、核心算法和业务交接，`models/routes/services` 管理存储、认证、任务和复核，`scripts/seed_demo.py` 与 `migrations` 负责初始化。
- `BACKEND_PORT`、`DB_PORT` 控制本机端口，`SEED_DEMO` 控制启动演示数据，`DB_PASSWORD` 和 `JWT_SECRET` 配置连接与签名。部署时使用独立签名密钥及数据库密码，并关闭演示数据。
- `Role`、`Stage`、`Decision` 位于 `src/constants/workflow.py`，用于 JWT、运行响应和复核接口。
- 停止本项目用 `docker compose down`，保留数据库与计算产物命名卷。

本项目采用 MIT 许可，详见 LICENSE。
