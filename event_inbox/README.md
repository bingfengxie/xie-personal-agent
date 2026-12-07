# event_inbox — 事件收件箱

对应文章的第一个原语。所有触发源（用户消息、webhook、定时器）都先写入一张持久化的
事件表，而不是直接调用 agent。这样并发事件不会启动互相竞争的两个 run，进程崩溃也不会
丢事件。

## 核心能力

- `EventStore.append()`：写入事件，支持 `(user_id, dedupe_key)` 去重。
- `EventStore.claim_batch()`：单 worker 原子领取一批事件；进程重启时 `reset_stale()`
  把卡在 `running` 的事件放回队列。
- `EventWorker`：按 `session_id` 分组并批处理；同一次 run 只由一个 worker 执行。
- `EventInboxServer`：`POST /events`、`POST /reply`、`GET /health`，快速返回 202。

## 扩展点

- `RunProcessor` 协议：替换 run 的执行方式（例如接入 Claude Managed Agents）。
- 事件历史可以迁到 Postgres/Redis：替换 `EventStore`，保持方法签名即可。
- 需要多 worker 时，把单行 claim 换成 `SELECT … FOR UPDATE SKIP LOCKED` 或队列服务。
- 外部内容（webhook）的 prompt injection 检查放在 run 内做，不要拖慢 handler。
