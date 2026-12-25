# CodeGraph-Agent MCP 接入

CodeGraph-Agent 作为 MCP Server 暴露只读代码理解工具，适合让 Claude Desktop、Cursor 或其他 MCP 客户端调用。写文件、运行测试和 Human-in-the-loop 审批仍由本机 Agent Harness 控制，不通过 MCP 绕过权限。

## 启动

```powershell
uv sync --project projects/codegraph-agent --extra mcp
uv run --project projects/codegraph-agent python projects/codegraph-agent/mcp_server.py `
  --workspace projects/deepwiki-open `
  --index projects/codegraph-agent/artifacts/deepwiki-index.json
```

暴露的工具：

- `search_code`
- `inspect_symbol`
- `trace_symbol`
- `build_logic_graph`

MCP Server 使用 stdio 传输，每个进程固定一个工作区和索引。索引必须与工作区根目录一致。

## 为什么只暴露只读工具

MCP 客户端可以来自不同宿主环境。将写文件和测试暴露出去会绕过当前的主机权限、审批、SHA-256 条件写入和沙盒策略。需要修改代码时，继续使用 CodeGraph-Agent 自己的 Agent API 和 Human-in-the-loop 流程。
