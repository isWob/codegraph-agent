# 网页流式进度

异步任务接口现在提供 SSE 进度流：

```http
GET /v1/agent/runs/{run_id}/events
Authorization: Bearer <service-key>
X-User-ID: <user-id>
```

事件包括：

- `run_started`
- `workspace_loaded`
- `approval_required`
- `run_finished`

前端用 `fetch` 读取 SSE 流并实时更新状态栏，同时继续轮询运行详情以刷新补丁审批卡片。流式进度不会把源码、密钥或模型隐藏推理内容发送到浏览器。
