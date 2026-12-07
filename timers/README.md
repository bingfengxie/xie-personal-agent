# timers — 定时器

对应文章的第二个原语。定时器让 agent 具备主动性，但它们不直接启动 run：

```
TimerStore (followup / schedule)
        ▲ 轮询
   Scheduler ──到期──▶ EventStore ──▶ Worker ──▶ Run
```

## 核心能力

- `TimerStore`：独立持久化表；`followup` 一次性、`schedule` 带 `recurrence_seconds`。
- `Scheduler.tick()`：找出到期定时器，写入 inbox（带确定性 dedupe key），然后：
  - followup 标记 `done`；
  - schedule 推进到下一个周期。
- 先写 inbox 再更新 timer，崩溃重试不会重复触发。

## 扩展点

- 用 cron 表达式替代固定间隔：扩展 `TimerStore` 的 recurrence 字段与
  `next_occurrence()`。
- 接 durable execution engine（Temporal 等）时，替换 `Scheduler.run()` 即可。
- 需要精确到秒的大规模调度时，把轮询换成数据库 `SELECT … FOR UPDATE SKIP LOCKED`
  或外部调度服务。
