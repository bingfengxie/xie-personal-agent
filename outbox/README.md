# outbox — 发件箱

对应文章的第五个原语。always-on agent 在后台工作，用户只看到结果，所以“怎么把结果
送达用户”本身就是一个需要持久化的环节。

## 核心能力

- `OutboxStore`：独立的出站消息表；`message` 和 `approval_request` 两种类型。
- `Dispatcher`：后台服务，领取 pending 消息并调用 `Sender` 发送。
- 发送失败自动退避重试；进程重启时 `reset_stale()` 恢复卡在 `sending` 的消息。
- 可选的 per-user pacing（`AGENT_OUTBOX_PACE`），避免 agent 变得聒噪。
- 默认 `LocalSender` 打印到终端并追加到 `data/outbox.jsonl`。

## 扩展点

- 实现 `Sender`：飞书/微信/邮件/Slack webhook 都可以。
- 想接 MCP Apps 的交互卡片时，让 `approval_request` 走同一个 outbox。
- 消息频率策略应按产品调优；文章建议先安静，再逐步争取用户注意力。
- 生产环境可把 `LocalSender` 换成带幂等键、限流和送达回执的队列消费者。
