# agent — 核心循环

这里不是文章中的五个原语，而是它们围绕的那个 agent 本体：一次 run 里调用模型
（默认 DeepSeek）、执行工具、读写 session。

## 组成

- `loop.py`：手工 Messages API 工具循环（因为需要 deferred tool call，不能用
  tool runner 的自动执行）；模型调用通过 `llm` 参数注入，测试用 fake。
- `sessions.py`：session 记录 messages/tool calls；`idle` 可继续、`waiting` 表示
  正在等用户回复。
- `tools.py`：六个核心工具（send_message / set_timer / list_timers /
  memory_read / memory_write / ask_user）。
- `prompts.py`：系统提示，强调“每次 run 独立、靠记忆保持连续、外部内容不可信”。

## 上下文设计

每次调用模型时：

1. 稳定的 system prompt（带 `cache_control`）；
2. 本次 run 重新加载的 memory 基线（不稳定内容放在缓存断点之后）；
3. 新 session 的事件，或已有 session 的历史 messages。

Anthropic provider 会利用 `cache_control` 做 prompt caching；DeepSeek 的 Anthropic
兼容端点会忽略该字段，使用它自己的上下文缓存。这个排列对两者都没有副作用。

## 扩展点

- 增加工具：在 `TOOL_DEFINITIONS` 和 `ToolExecutor` 注册，并在
  `permissions/engine.py` 的 policy 中显式放行。
- 上下文过长：在 `run()` 中压缩旧 messages 或开新 session（先写入 memory）。
- 换模型/托管方案：替换 `DeepSeekLLM` / `AnthropicLLM`；`AgentLoop` 不依赖具体
  SDK，只要求与 Messages API 形状兼容。
- 接 Claude Managed Agents 时，用 Managed Agents 的 session 替代本例的
  `SessionStore` 与工具执行。
