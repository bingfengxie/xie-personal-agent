# xie-personal-agent

一个按 Anthropic 文章 [Building always-on agents](https://claude.com/resources/articles/building-always-on-agents)
实现的个人常驻 Agent。默认使用 **DeepSeek**（`deepseek-flash`，走 DeepSeek 的
Anthropic 兼容端点），也支持切换回 Claude。它的大部分时间在休眠，被事件唤醒后完成
一次 run，再回到休眠；连续性来自持久记忆，而不是常驻对话。

## 五个核心组件

文章把 always-on agent 的周边架构拆成五个原语。本项目按原语分文件夹：

| 文件夹 | 原语 | 本项目实现的核心能力 | 扩展点 |
|---|---|---|---|
| [`event_inbox/`](event_inbox/) | Event inbox | 持久化事件表、HTTP handler、单 worker、去重、批处理、崩溃恢复 | 换队列/数据库、多 worker、run 内注入检查 |
| [`timers/`](timers/) | Timers | follow-up 与 schedule、独立存储、Scheduler 到期写入 inbox | cron、durable execution engine |
| [`memory/`](memory/) | Memory | 持久目录：instructions / notes / progress / 已发送消息；精简基线按需读取 | 对象存储、检索、dreaming |
| [`permissions/`](permissions/) | Permissions | allow/block/defer 策略、auto-mode 分类器、凭据代理、deferred tool call | LLM 分类器、Vault、审批过期策略 |
| [`outbox/`](outbox/) | Outbox | 出站消息表、Dispatcher、失败重试、发送节奏、审批请求 | 飞书/邮件/Slack sender、交互卡片 |

`agent/` 是这五个原语围绕的 agent 本体（Messages API 工具循环、session、工具），
不是文章中的原语；`runtime.py` 负责把全部组件接起来。

## 架构

```
  用户消息 / webhook / timer 触发
              │
              ▼
      ┌───────────────┐  claim batch   ┌──────────────┐
      │  Event Inbox  │───────────────▶│    Worker    │
      │  (SQLite)     │                └──────┬───────┘
      └───────────────┘                       │ run
              ▲                               ▼
              │                    ┌──────────────────────────┐
              │                    │  AgentLoop (LLM API)      │
              │                    │   ├─ Memory（文件）       │
              │                    │   ├─ Permissions         │
              │                    │   │   ├─ policy          │
              │                    │   │   ├─ classifier      │
              │                    │   │   └─ deferred calls  │
              │                    │   └─ Tools               │
              │                    └────────────┬─────────────┘
              │                                 │ send / ask
              │                                 ▼
              │                    ┌──────────────────────────┐
              │                    │   Outbox + Dispatcher    │──▶ 用户
              │                    └──────────────────────────┘
              │                                 │
              └──────────── 用户回复 / 审批 ──────┘

  Timers ──Scheduler 轮询到期──▶ Event Inbox
```

一次完整循环：

1. 事件源把事件写入 inbox（HTTP handler 快速返回 202），worker 被唤醒。
2. worker 原子领取一批事件；同 session 的事件合并，回复类事件恢复原 session。
3. run 载入 system prompt、工具定义和 memory 基线，调用模型（默认 DeepSeek）。
4. 每个工具调用先过权限：`allow` 直接执行，`block` 返回错误，`defer` 保存 session
   到半途并结束本次 run。
5. `send_message` 写入 outbox；`set_timer` 写入 timers；记忆工具写回磁盘。
6. Dispatcher 投递消息；用户回复走 `/reply` 回到 inbox，下一次 run 继续。
7. 定时器到期由 Scheduler 写入 inbox，形成下一轮唤醒。

## 快速开始

依赖由 uv 管理：

```bash
uv sync
cp .env.example .env      # 可选：改模型、端口、数据目录

export DEEPSEEK_API_KEY=sk-...   # 默认 provider
# 可选：export AGENT_MODEL=deepseek-v4-pro
```

> 如果当前 shell 里激活了别的虚拟环境，uv 可能提示 `VIRTUAL_ENV ... does not
> match`；uv 会忽略它并使用本项目的 `.venv`，可以忽略该提示或先 `deactivate`。

### 可选：切换回 Anthropic

```bash
export AGENT_PROVIDER=anthropic
export AGENT_MODEL=claude-opus-5-5
ant auth login                  # 或 export ANTHROPIC_API_KEY=sk-ant-...
```

> 如果你在 Claude Code 里看到自己的 `/login` 即将过期，先运行 `/login`，否则
> Claude Code 可能切换到这个 Console 登录并计费。

启动 agent：

```bash
uv run python main.py serve
```

另开终端发事件：

```bash
uv run python main.py post --user alice --text "一小时后提醒我喝水"
uv run python main.py post --user alice --text "记住：我每周一上午10点开周会"
uv run python main.py post --user alice --text "每周五下午5点总结这周做了什么"
```

agent 的消息由 `LocalSender` 打印在 `serve` 终端，同时追加到
`data/outbox.jsonl`。查看状态与记忆：

```bash
uv run python main.py status
uv run python main.py memory --user alice
```

审批 / 提问走 `/reply`（`serve` 终端会打印确切的 session id）：

```bash
uv run python main.py reply --session ses_xxx --text "9点"
uv run python main.py reply --session ses_xxx --approve
uv run python main.py reply --session ses_xxx --deny
```

## HTTP 接口

默认只绑定 `127.0.0.1:8765`，没有鉴权，不要直接暴露到公网。

### 事件去重

- 带 `dedupe_key` 的事件：按 `(user_id, dedupe_key)` 永久去重，适合 webhook id、
  定时器触发 id。
- 不带 key 的事件：默认 60 秒内，相同 `(user_id, type, payload, session_id)` 视为
  重复提交（双击、网络重试），返回已有事件的 id。窗口用 `AGENT_DEDUPE_WINDOW` 调整。
- 失败事件不参与内容去重，所以修好配置后可以直接重发同一条消息。
- CLI 也可以显式指定：`--dedupe-key "..."`。

```bash
# 写入事件（webhook 也可以直接打这个接口）
curl -s http://127.0.0.1:8765/events \
  -H 'Content-Type: application/json' \
  -d '{
    "user_id": "alice",
    "type": "user_message",
    "payload": {"text": "帮我整理今天的邮件"},
    "dedupe_key": "mail-2026-12-07"
  }'

# 回复 session / 审批
curl -s http://127.0.0.1:8765/reply \
  -H 'Content-Type: application/json' \
  -d '{"session_id": "ses_xxx", "text": "9点", "approved": true}'

curl -s http://127.0.0.1:8765/health
```

## 目录

```
.
├── event_inbox/     # 原语 1：持久事件表 + handler + worker
├── timers/          # 原语 2：follow-up / schedule + scheduler
├── memory/          # 原语 3：文件记忆与基线
├── permissions/     # 原语 4：策略 / 分类器 / 凭据代理 / deferred calls
├── outbox/          # 原语 5：出站消息 + dispatcher
├── agent/           # 核心 loop / session / tools / prompt
├── runtime.py       # 组件装配与后台线程
├── main.py          # CLI：serve / post / reply / status / memory
├── config.py        # 环境变量与 .env
├── storage.py       # 共享 SQLite 工具
└── tests/           # 不依赖网络和 API key 的测试
```

数据默认落在 `data/`：

```
data/
├── agent.db            # events / timers / sessions / outbox / deferred_calls
├── memory/<user_id>/   # 文件记忆
└── outbox.jsonl        # 实际投递日志
```

## 常见问题

### 启动失败：没有找到 DEEPSEEK_API_KEY

默认 provider 是 DeepSeek。启动时会检查凭据并直接报错；在启动 `serve` 的终端设置：

```bash
export DEEPSEEK_API_KEY=sk-...
# 可选：export AGENT_MODEL=deepseek-v4-pro
uv run python main.py serve
```

如果改用 Anthropic（`AGENT_PROVIDER=anthropic`），则需要 `ANTHROPIC_API_KEY`、
`ANTHROPIC_AUTH_TOKEN` 或 `ant auth login`；三种都没有时启动同样会直接报错。
模型名需要通过 `AGENT_MODEL` 覆盖成服务商支持的模型。

### 同一条消息发了多次

默认 60 秒内容去重窗口见上面的“事件去重”。超出窗口后相同内容会被当作新事件；
如果希望永远幂等，请传入稳定的 `--dedupe-key`。

## 设计选择与边界

- **单 worker**：同一时间只有一个 worker 领取事件，避免并发 run 互相覆盖。多用户时
  按 user 分批；水平扩展需要换成带锁的队列。
- **至少一次**：inbox 和 timer 先写后更新，进程崩溃会重试；工具副作用（例如已发出的
  消息）可能重复一次。生产环境需要幂等键或去重表。内容去重窗口只是防误触，不是严格
  exactly-once。
- **deferred call 暂停整个 session**：半途的 assistant tool_use 必须等用户回复才能
  注入 `tool_result`。等待期间同一 session 的其他事件会开启新 session。
- **消息不是必发**：run 可以什么都不发。系统提示要求“先安静，值得说才发”。
- **未实现 dreaming / 自动压缩**：记忆会持续增长；文章把这些作为后续能力，本项目
  在 README 和各模块扩展点里留了口子。
- **凭据代理在本进程内**：接口与 out-of-process proxy 一致，生产环境应把它拆成独立
  服务，agent 永远不持有真实凭据。
- **本地个人使用**：HTTP 无鉴权、数据未加密、外部内容只做了提示层防护；上线前需要
  补 auth、注入检测和审计。

## 测试

测试用脚本化模型替代真实 API，覆盖五个原语、HTTP handler 和端到端循环：

```bash
uv run pytest -q
```

包括：

- 事件去重、批量领取、失败重试、崩溃恢复；
- follow-up 只触发一次、schedule 推进周期；
- 记忆基线、路径校验、原子写入；
- 权限放行/阻止/升级、凭据注入、deferred 生命周期；
- outbox 投递、退避重试、发送节奏；
- “用户消息 → 设置定时器 → 定时器触发 → 再次发消息”；
- “ask_user 暂停 → 用户回复 → 恢复同一 session”；
- “修改长期 instructions 需要审批，批准/拒绝两条路径”。

## 与 Managed Agents 的关系

文章还给了托管方案：Claude Managed Agents 提供托管的记忆存储、沙箱、凭据 vault、
权限策略和 scheduled deployments。本项目走的是文章的 **self-hosted 自定义构建**
路径，方便看清每个原语的职责。若之后想减少自建基础设施，可以保留 inbox/outbox，
把 `AgentLoop` 与 `SessionStore` 换成 Managed Agents 的 session API。
