# 网页多轮会话

## API

创建会话：

```http
POST /v1/agent/conversations
Authorization: Bearer <service-key>
X-User-ID: user-001
```

提交任务时携带返回的 `conversation_id`：

```json
{
  "task": "继续解释 run_tests 的超时清理",
  "conversation_id": "<conversation-id>"
}
```

查询会话：

```http
GET /v1/agent/conversations/<conversation-id>
```

服务会把最近消息和有限摘要放入下一次 Agent 输入。每次完成的任务仍然有独立
`run_id`，便于查询本次运行的状态、工具轨迹和模型用量。

## 身份隔离

`X-User-ID` 应由可信的 API Gateway 根据登录身份注入。浏览器本地前端生成匿名 ID，
适合单机学习环境。共享服务密钥本身只能证明调用方拥有密钥，不能提供真实用户身份。
生产环境应使用 OIDC/JWT 的 `sub` 和 `tenant` claims，并由网关签发或验证用户身份，
不要把客户端任意填写的 header 当成安全认证依据。

## 上下文策略

- 最近 8 条消息进入下一轮模型上下文
- 超过 12 条消息后，较早消息压缩为有限摘要
- 每次回答仍然重新读取当前源码，历史消息只作为线索
- 点击“新建会话”会生成新的上下文边界
