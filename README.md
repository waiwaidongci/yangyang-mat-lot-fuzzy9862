# 运动地垫底纹分级

弈田体育地材厂两条覆纹线的来料实验室的纯后端工作流。每班从底纹卷材上裁片并在三个档位量摩擦、凸纹深度和压回量。原先把三读数换算成一个等级，双纹过渡片易碰到切线，返样又不能看见两种相邻等级的隶属差。向裁片复核台交接有序纹组、次选等级和两组隶属度，过渡片可两档对照复测。

## 本机启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18284/healthz
curl --fail http://127.0.0.1:18284/api/workflow
```

直接访问 API 使用端口 19284，通过网关使用 18284，PostgreSQL 映射至 17784。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `mat-grip-crossline-Q8.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-mat-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |
| finance | 登记供方与地垫卷、按抽样更正重算、开具付款凭据、回读差额去向 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/mat-underside-coupons` 定位 `mat-grip-crossline-Q8.csv`。自有批次通过 `POST /api/mat-underside-coupons` 以名称和 JSON 行导入。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。该结果的 `handoff.review_ids` 列出待复核项。
5. 审核员检查 模糊 C 均值 指标 `holdout_mean_distance`。门槛为 ≤ 0.52，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18284/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-mat-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 业务发布接口

审批通过后，`GET /api/runs/{id}/release/mat-grade-memberships` 发布运动地垫底纹分级的交接结果，主字段为 `texture_grade`。
参数 `mode=all|routine|review` 用于筛选，`limit` 和 `offset` 用于分页。
按 `texture_grade` 返回分组数量和复核数，可把 `group_totals` 中的键传给 `group` 取得组内分页。
响应包含原始观测批次 SHA-256，便于下游追踪。

## 地垫卷结料款

分级经 reviewer 批准后，finance 角色按整卷结料款。沿用已发布的三档隶属度，按裁片入样概率的倒数加权（Horvitz–Thompson 口径），把抽样隶属度折成整卷各档占比，再用各档单价乘卷长得到应付额。金额一律按分（两位小数、四舍五入）记账。

1. `POST /api/roll-settlements/suppliers` 登记供方。供方带一个有符号的结转余额 `credit_balance`：正数是多付留存、下笔扣减；负数是少付待补、下笔加收到现金里。
2. `POST /api/roll-settlements/rolls` 凭已批准的 `grading_run_id`、卷号、卷长、三档单价和抽样记录（`coupon_id` + `inclusion_probability`）建卷并首次定价。
3. 晚到的抽样记录或概率更正走 `PUT /api/roll-settlements/rolls/{roll_no}/samples`，按新概率重算整卷占比和现应付，并在台账追加一条 `correction`。
4. 更正与付款并发时，先锁供方行再锁卷行，按入账先后串行处理。未付卷直接按新额重定价、不动余额；已付卷保留首张凭据的原金额，差额全部转入供方余额。
5. `POST /api/roll-settlements/rolls/{roll_no}/payments` 开具付款凭据，**必须**带 `Idempotency-Key`。同键重试返回原凭据，不重复扣补。多付在下一笔卷款里扣、扣不完继续结转；少付随下笔现金补收并结清。
6. `GET /api/roll-settlements/rolls/{roll_no}` 凭卷号回读原凭据金额（`original_amount`）、现应付（`current_amount`）、差额（`difference.delta`）及其去向（`difference.destination`），并附完整台账 `ledger_trail` 与凭据列表。

付款凭据的 `cash_amount` 是实际现金，`credit_applied` 是本笔动用的结转额度；台账事件按卷内单调 `seq` 记录入账顺序，更正事件的 `routed_to` 标明差额是进了 `open_roll` 还是 `supplier_balance`。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `dry_grip` | 0.05–2 |
| `wet_grip` | 0.02–1.6 |
| `relief_mm` | 0.03–5 |
| `recovery_pct` | 0–100 |

调优字段为 `fuzziness`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
