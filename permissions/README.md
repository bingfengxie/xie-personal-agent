# permissions — 权限

对应文章的第四个原语，也是 always-on agent 风险最高的地方：run 无人值守，但持有
用户的访问权限。每次工具调用都归入三种结果之一：`allow` / `block` / `defer`。

## 核心能力

- `PermissionPolicy`：显式规则表（allow / block / defer / default）。
- `RiskClassifier` + `DefaultClassifier`：auto mode 风格的二次审查，只能收紧决定。
  默认会把“修改长期 instructions”升级为 defer。
- `CredentialStore` / `CredentialProxy`：agent 只发不带凭据的请求，由代理按 host
  在出口注入凭据；改造成独立服务即可实现文章推荐的 out-of-process proxy。
- `DeferredCallStore`：defer 时把 session 停在 tool_use 中间并持久化；用户回复作为
  新事件进入 inbox，下一次 run 注入 `tool_result` 继续。

## 扩展点

- 把 `DefaultClassifier` 换成 LLM 分类器或护栏模型。
- 为高风险工具新增规则，或按工具参数（金额、域名、收件人）动态判断。
- 接入 Secrets Manager / Vault，替换 `CredentialStore.from_env()`。
- 生产环境应为 defer 增加过期时间、重复回答保护和多用户审批路由。
