# V4 售后服务升级与验收

## 升级顺序

1. 暂停新请求，等在途操作完成，停旧 API 和后台进程。备份业务库和检查点，记录未完成审批、预占和待对账命令。迁移要求 PostgreSQL 15 或更高版本。
2. 在独立迁移进程中将 `DATABASE_URL` 指向有迁移权限的账号，执行 `python scripts/migrate.py`，核对 `schema_migrations` 已包含 [0029_admission.sql](../migrations/sql/0029_admission.sql)。检查点另行初始化。若有多个实例，先由单个实例建表，随后关闭 `CHECKPOINT_SETUP_ON_START`。
3. 切换到下表中的运行时凭据，用同一版本分别启动三个进程。先启动后台进程，再启用 API。新单默认 V4，已有工单按创建时的版本恢复。
4. 检查 `/ready`、工单事件和人工队列，先在隔离环境走完下方验收流程。异常时暂停流量和新命令派发，核对外部回执及未结预占。在核实数据库兼容性前，避免混用新旧代码或重放命令。

| 进程 | 启动命令 | 用途 |
|---|---|---|
| agent-worker | `python -m scripts.run_agent` | 领取工单，执行对话和恢复审批、质检中断 |
| worker | `python scripts/run_worker.py` | 派发业务命令、回查结果、检查超期任务 |
| api | `uvicorn app.main:app --host 0.0.0.0 --port 8000` | 受理请求、事件订阅和人工工作台 |

## 运行配置

| 配置 | 部署要求 |
|---|---|
| `APP_ENV=production` | 强制异步执行。开发和测试默认同步，可用 `AGENT_ASYNC_ENABLED=true` 演练异步 |
| `DATABASE_URL`、`WORKER_DATABASE_URL` | 同一业务库的应用账号和独立后台账号，分别使用 `postgresql+asyncpg://` 连接。运行时避免使用迁移账号 |
| `CHECKPOINT_BACKEND=postgres`、`CHECKPOINT_STRICT=true` | API 和 Agent 共享持久化检查点，用 `CHECKPOINT_DATABASE_URL` 配置独立账号的 `postgresql://` 连接 |
| `JWT_SECRET` | 通过密钥管理系统注入至少 32 字节的独立密钥。对接身份服务并验证签发方、租户、用户和角色。模拟身份头仅供开发测试 |
| `OMS_MCP_URL`、`TMS_MCP_URL`、`FINANCE_MCP_URL` | 各自使用 HTTPS，配置 `MCP_SERVICE_TOKEN`。联调前核对服务的鉴权、幂等键、回执和状态查询契约 |
| `AGENT_LEASE_SECONDS`、`AGENT_RUN_TIMEOUT_SECONDS` | 默认分别为 90 秒和 180 秒。任务执行期间续租，失去租约后由其他实例接管，无法确认的结果需人工核实 |

Compose 是本地联调模板，包含模拟服务和开发账号。生产部署需替换示例密钥、检查点账号和端点。以下开关默认关闭。逐项完成预发布验收、重复请求验证、故障演练和对账后，再按业务授权单独开放。

```dotenv
FINANCE_REAL_WRITES_ENABLED=false
RESHIPMENT_WRITES_ENABLED=false
INTERCEPT_WRITES_ENABLED=false
EXPEDITE_WRITES_ENABLED=false
```

## 客户端与工作台

- 创建工单后向 `POST /api/v1/tickets/{ticket_id}/messages` 提交消息。同一轮重试复用 `message_id`。收到 `QUEUED` 后保存 `run_id`，订阅 `GET /api/v1/tickets/{ticket_id}/events` 跟踪结果。查询最近消息用 `GET /api/v1/tickets/{ticket_id}/history`。
- 收到 `return_required` 后，工单本人向 `POST /api/v1/tickets/{ticket_id}/case` 提交 `{"run_id":"当前运行的 UUID","action":"SHIP","note":"退货运单号"}`。仓库人员用相同接口先提交 `RECEIVE`，再提交 `PASS` 或 `FAIL`，在 `note` 填写收货和质检依据。全程期限 14 天。质检未通过或超时转人工，部分合格应交人工核实。质检通过后继续订单、报价、风控和审批流程。
- 工作台入口为 `/api/v1/review`。仓库角色默认为 `warehouse`。审核员可领取 `CLAIM`、回复 `REPLY`、转交 `TRANSFER`（用 `target` 指定账号）、释放 `RELEASE`、结案 `CLOSE` 或退回用户补充 `HAND_BACK`。回复内容对用户可见。
- 补发、拦截和催派的状态查询须返回写入时的 `idempotency_key` 和对应的 `order_id` 或 `waybill_no`。缺失或不匹配的回执不能自动确认本次操作。
- 待对账工单由财务角色领取。核对外部记录后可用 `RECHECK` 发起复查。复查不会直接标记已支付。未确认外部结果时禁止直接结案，避免手动重复派发。

## 验收与告警

- `/health` 检查进程存活。`/ready` 检查存储、检查点及启动配置。异步模式下任一类后台进程缺失心跳或心跳超过 60 秒也会返回 503。
- 限制 `/metrics` 的访问范围。将 [告警规则](../ops/alerts.yml) 接入 Prometheus，校对抓取任务名 `aftersale` 并配置告警通知。示例阈值需结合流量调整。积压时先核对心跳和下游延迟，再考虑扩容。
- 在已迁移的隔离库配置 `TEST_APP_DSN`、`TEST_REQUEST_DSN` 和 `CHECKPOINT_TEST_DSN`，分别使用应用、后台和检查点角色。执行 `python -m pytest -q`。检查退货、审批后重启、租约过期接管及命令唯一性。
- 执行 `python -m scripts.eval_conversations --repeat 40 --concurrency 8` 评估模拟会话。配置真实模型后可加 `--live-model`，会向模型服务发送合成用例并产生调用费用。该评测不能衡量线上 HTTP、数据库和下游服务的整体吞吐。
- 上线前还需在预发布环境演练进程中断、真实下游超时、重复回执、备份恢复和告警送达。仓库收货与质检目前由工作台录入，未直接接入 WMS。

## 流量控制与模型降级

- 新建工单和提交消息共享 60 秒滑动窗口。每用户默认 120 次，每租户 1200 次。单租户排队及运行中的对话任务默认上限为 100。调整 `API_USER_PER_MINUTE`、`API_TENANT_PER_MINUTE` 和 `AGENT_TENANT_CAPACITY` 前先根据实际容量压测。PostgreSQL 通过事务锁串行核算同一租户的新增请求，不在锁内调用模型。内存模式仅限单进程。
- 超限返回 HTTP 429，客户端遵循 `Retry-After` 并沿用原幂等键。同键同内容的重试直接返回原结果，冲突仍返回 409。审批、仓库质检、查询等不使用该额度。排查时记录响应头 `X-Trace-Id`，避免在追踪编号中放入个人信息。
- `LLM_RUN_CALL_LIMIT=12`、`LLM_RUN_TOKEN_BUDGET=65536` 按每次图执行共享，包括重试与结构化修复。每次调用先按输入估算值和最大输出预留，收到用量后据实调整，未返回用量的请求保留预估消耗。恢复审批或进程重启后重新计数。费用结算仍以模型服务商记录为准。
- 主模型耗尽重试次数后，仅在连接中断、超时、HTTP 408、429 或 5xx 时尝试一次同端点的 `LLM_FALLBACK_MODEL`。默认留空。小模型和主模型共用端点时，小模型临时故障可切换主模型。鉴权错误和模型拒答不切换。意图识别不可用时转人工。
- 对明确的监管介入请求转人工，对高置信度指令覆盖请求拒绝处理。含明显验证码、支付密码等凭据的文本返回 422 和 `REMOVE_CREDENTIALS`，客户端应引导用户去掉凭据再发。规则仅覆盖常见表达。

## 对话与人工队列

- 工单在等待补充信息时，用户可以说“先查一下物流，订单 o_1002”。系统保留一项未提交的售后草稿。用户回复“继续刚才的申请”后恢复原订单和待补字段，再按原流程重新核实。草稿不携带审批、预占或执行权限。“两个都不要了”仅清除草稿，已提交的业务需另行核实。
- `GET /api/v1/review/queue` 支持 `status`、`offset` 和 `limit`，按权限和状态筛选后分页，返回 `has_more`。每页最多 100 条。队列随处理进度变化，操作前需核对工单号和当前状态。

## 指标采集

[Prometheus 配置](../ops/prometheus.yml) 适用于同一 Compose 网络，每种服务各一个副本。将配置与 [告警规则](../ops/alerts.yml) 挂载到 Prometheus 容器的 `/etc/prometheus/`。API 暴露 `/metrics`，两个后台容器使用内部端口 9102。独立运行时设置 `WORKER_METRICS_PORT` 开启采集，默认仅绑定本机，多个进程需要分配不同端口。多副本环境应逐实例抓取。告警接收人和通知渠道另行配置。
