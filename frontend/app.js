"use strict";

const $ = (id) => document.getElementById(id);
const graphSvg = $("graphCanvas");
let graphData = null;
let transform = { x: 0, y: 0, scale: 1 };
let drag = null;
const approvalCards = new Map();

function apiKey() {
  return $("apiKey").value.trim();
}

function userId() {
  let value = window.localStorage.getItem("codegraph-user-id");
  if (!value) {
    value = (window.crypto && crypto.randomUUID) ? crypto.randomUUID() :
      `browser-${Date.now()}-${Math.random().toString(16).slice(2)}`;
    window.localStorage.setItem("codegraph-user-id", value);
  }
  return value;
}

function conversationId() {
  return window.localStorage.getItem("codegraph-conversation-id") || "";
}

function newConversation() {
  window.localStorage.removeItem("codegraph-conversation-id");
  setStatus("agentStatus", "已新建会话，下一次提问会创建新的上下文。", "ok");
}

function setStatus(id, text, kind = "") {
  const element = $(id);
  element.textContent = text;
  element.className = `status ${kind}`.trim();
}

async function requestJson(path, options = {}) {
  const key = apiKey();
  if (!key) throw new Error("请先输入本地服务访问密钥。");
  const response = await fetch(path, {
    ...options,
    headers: {
      "Authorization": `Bearer ${key}`,
      "X-User-ID": userId(),
      "Content-Type": "application/json",
      ...(options.headers || {}),
    },
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = body.detail || `请求失败，HTTP ${response.status}`;
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail, null, 2));
  }
  return body;
}

async function ensureConversation() {
  const existing = conversationId();
  if (existing) return existing;
  const created = await requestJson("/v1/agent/conversations", { method: "POST" });
  window.localStorage.setItem("codegraph-conversation-id", created.conversation_id);
  return created.conversation_id;
}

function svgElement(name, attrs = {}) {
  const element = document.createElementNS("http://www.w3.org/2000/svg", name);
  for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, String(value));
  return element;
}

function nodeLayout(nodes) {
  const groups = new Map();
  for (const node of nodes) {
    const key = node.side === "root" ? "root" : `${node.side}-${node.distance}`;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(node);
  }
  const positions = new Map();
  for (const [key, group] of groups.entries()) {
    group.sort((a, b) => a.id.localeCompare(b.id));
    const [side, distanceText] = key.split("-");
    const distance = Number(distanceText || 0);
    let x = 455;
    if (side === "incoming") x = 235 - Math.max(0, distance - 1) * 205;
    if (side === "outgoing") x = 675 + Math.max(0, distance - 1) * 205;
    const gap = 95;
    const total = (group.length - 1) * gap;
    group.forEach((node, index) => {
      positions.set(node.id, { x, y: 285 - total / 2 + index * gap });
    });
  }
  return positions;
}

function setNodeDetails(node) {
  const panel = $("nodeDetails");
  panel.replaceChildren();
  const title = document.createElement("h3");
  title.textContent = node.qualname || node.name;
  const id = document.createElement("p");
  id.className = "symbol-id";
  id.textContent = node.id;
  const type = document.createElement("p");
  type.className = "source-line";
  type.textContent = `${node.kind} · ${node.path}:${node.start}-${node.end}`;
  const signature = document.createElement("pre");
  signature.className = "signature";
  signature.textContent = node.signature || node.name;
  const description = document.createElement("p");
  description.className = "description";
  description.textContent = node.description || "源码中没有文档字符串，显示符号位置作为说明。";
  panel.append(title, id, type, signature, description);
}

function renderGraph(data) {
  graphData = data;
  transform = { x: 0, y: 0, scale: 1 };
  graphSvg.replaceChildren();
  const defs = svgElement("defs");
  const marker = svgElement("marker", {
    id: "arrow", viewBox: "0 0 10 10", refX: "9", refY: "5",
    markerWidth: "7", markerHeight: "7", orient: "auto-start-reverse",
  });
  marker.append(svgElement("path", { d: "M 0 0 L 10 5 L 0 10 z", fill: "#91a4b8" }));
  defs.append(marker);
  graphSvg.append(defs);
  const layer = svgElement("g", { id: "graphLayer" });
  graphSvg.append(layer);
  const positions = nodeLayout(data.nodes);
  const nodeById = new Map(data.nodes.map((node) => [node.id, node]));

  for (const edge of data.edges) {
    const from = positions.get(edge.from);
    const to = positions.get(edge.to);
    if (!from || !to) continue;
    const x1 = from.x + 90;
    const x2 = to.x + 90;
    const path = svgElement("path", {
      d: `M ${x1} ${from.y + 29} C ${(x1 + x2) / 2} ${from.y + 29}, ${(x1 + x2) / 2} ${to.y + 29}, ${x2} ${to.y + 29}`,
      class: "graph-edge", "marker-end": "url(#arrow)",
    });
    layer.append(path);
    const label = svgElement("text", {
      x: (x1 + x2) / 2, y: (from.y + to.y) / 2 + 23, class: "edge-label",
      "text-anchor": "middle",
    });
    label.textContent = edge.relation;
    layer.append(label);
  }

  for (const node of data.nodes) {
    const point = positions.get(node.id);
    if (!point) continue;
    const kind = node.side === "root" ? "root" : node.kind === "class" ? "class" : "function";
    const group = svgElement("g", { transform: `translate(${point.x}, ${point.y})`,
      class: `graph-node node-${kind}`, tabindex: "0", role: "button",
      "aria-label": `${node.qualname}, ${node.path}:${node.start}` });
    group.append(svgElement("rect", { width: 190, height: 58, class: "node-box" }));
    const title = svgElement("text", { x: 10, y: 22, class: "node-title" });
    title.textContent = (node.qualname || node.name).slice(-25);
    const meta = svgElement("text", { x: 10, y: 42, class: "node-meta" });
    meta.textContent = `${node.kind} · ${node.path}:${node.start}`.slice(0, 38);
    group.append(title, meta);
    group.addEventListener("click", () => setNodeDetails(node));
    group.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") setNodeDetails(node);
    });
    layer.append(group);
  }
  const unresolved = [];
  for (const [symbolId, calls] of Object.entries(data.unresolved_calls || {})) {
    for (const call of calls || []) {
      unresolved.push(`${symbolId}:${call.line ?? "?"}  ${call.expr || "未知调用"}`);
    }
  }
  $("unresolvedSummary").textContent = `未解析调用（${unresolved.length}）`;
  $("unresolvedCalls").textContent = unresolved.length ? unresolved.join("\n") : "没有记录未解析调用。";
  setNodeDetails(nodeById.get(data.root) || data.nodes[0]);
  $("graphMessage").textContent = `${data.nodes.length} 个符号节点，${data.edges.length} 条已解析关系，${unresolved.length} 条未解析调用。`;
}

async function loadGraph() {
  const button = $("loadGraph");
  button.disabled = true;
  $("graphMessage").className = "message";
  $("graphMessage").textContent = "正在读取静态调用关系……";
  try {
    const data = await requestJson("/v1/graph", {
      method: "POST",
      body: JSON.stringify({
        symbol_id: $("symbolId").value.trim(),
        direction: $("direction").value,
        depth: Number($("depth").value),
        node_limit: 60,
      }),
    });
    renderGraph(data);
  } catch (error) {
    $("graphMessage").className = "message error";
    $("graphMessage").textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

async function runAgent() {
  const button = $("runAgent");
  const task = $("task").value.trim();
  if (!task) {
    setStatus("agentStatus", "请填写问题。", "error");
    return;
  }
  button.disabled = true;
  const allowWrites = $("allowWebWrites").checked;
  setStatus("agentStatus", allowWrites ? "任务已提交，等待模型和可能的补丁审批……" : "任务已提交……");
  $("agentAnswer").textContent = "";
  $("agentTrace").textContent = "";
  $("approvalQueue").replaceChildren();
  try {
    const conversation = await ensureConversation();
    const started = await requestJson("/v1/agent/runs", {
      method: "POST", body: JSON.stringify({
        task, allow_writes: allowWrites, conversation_id: conversation,
        repository_url: $("repositoryUrl").value.trim() || null,
        commit: $("repositoryCommit").value.trim() || null,
        publish_pull_request: $("publishPullRequest").checked,
        allow_tests: Boolean($("testDir").value.trim()),
        test_dir: $("testDir").value.trim() || null,
        test_docker_image: $("testImage").value.trim() || null,
      }),
    });
    streamRunProgress(started.run_id).catch((error) => {
      setStatus("agentStatus", error.message, "error");
    });
    const result = await pollRun(started.run_id);
    const planText = result.plan
      ? `${result.plan.goal}\n${(result.plan.steps || []).map((step) => `• ${step.id} ${step.action}`).join("\n")}\n完成标准：${(result.plan.done_when || []).join("；")}`
      : "";
    $("agentAnswer").textContent = (planText ? `执行计划\n${planText}\n\n最终回答\n` : "")
      + (result.answer || "没有生成回答。");
    $("agentTrace").textContent = JSON.stringify({
      run_id: result.run_id, model_calls: result.model_calls,
      plan_review: result.plan_review, memory_ids: result.memory_ids,
      tool_calls: result.tool_events, usage: result.usage,
      pull_request: result.pull_request, delivery_error: result.delivery_error,
    }, null, 2);
    if (result.delivery_error) {
      $("agentAnswer").textContent += `\n\n交付提醒：${result.delivery_error}`;
    }
    if (result.pull_request && result.pull_request.pull_request_url) {
      $("agentAnswer").textContent += `\n\nPull Request：${result.pull_request.pull_request_url}`;
    }
    setStatus("agentStatus", result.status === "completed"
      ? `任务完成 · ${result.model_calls} 次模型调用 · ${result.tool_calls} 次工具调用${result.delivery_error ? " · 交付需处理" : ""}`
      : `结束状态：${result.status}`, result.status === "completed" ? "ok" : "error");
  } catch (error) {
    $("agentAnswer").textContent = error.message;
    let summary = "运行失败";
    try {
      const detail = JSON.parse(error.message);
      if (detail.status) summary = `运行失败：${detail.status}`;
      if (detail.hint) $("agentAnswer").textContent += `\n\n建议：${detail.hint}`;
      if (detail.run_id) $("agentAnswer").textContent += `\n运行 ID：${detail.run_id}`;
    } catch (_) {}
    setStatus("agentStatus", summary, "error");
  } finally {
    button.disabled = false;
  }
}

function sleep(ms) {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

function renderPendingApprovals(run) {
  const container = $("approvalQueue");
  const activeIds = new Set();
  for (const approval of run.pending_approvals || []) {
    activeIds.add(approval.approval_id);
    let card = approvalCards.get(approval.approval_id);
    if (!card) {
      card = document.createElement("section");
      card.className = "approval-card";
      card.dataset.approvalId = approval.approval_id;
      const title = document.createElement("h3");
      title.className = "approval-title";
      const explain = document.createElement("p");
      explain.className = "muted";
      explain.textContent = "请逐行审阅 diff。批准后服务才会写入这个文件，拒绝会让 Agent 收到拒绝结果。";
      const diff = document.createElement("pre");
      diff.className = "approval-diff";
      const actions = document.createElement("div");
      actions.className = "approval-actions";
      const approve = document.createElement("button");
      approve.className = "approve-button";
      approve.textContent = "批准此补丁";
      const reject = document.createElement("button");
      reject.className = "reject-button";
      reject.textContent = "拒绝此补丁";
      const status = document.createElement("span");
      status.className = "status approval-status";
      approve.addEventListener("click", () => decideApproval(
        run.run_id, card._approval, "approve", status, approve, reject));
      reject.addEventListener("click", () => decideApproval(
        run.run_id, card._approval, "reject", status, approve, reject));
      actions.append(approve, reject, status);
      card.append(title, explain, diff, actions);
      approvalCards.set(approval.approval_id, card);
      container.append(card);
    }
    card._approval = approval;
    card.querySelector(".approval-title").textContent = `需要审批文件修改：${approval.path}`;
    const diff = card.querySelector(".approval-diff");
    if (diff.textContent !== approval.diff) diff.textContent = approval.diff;
  }
  for (const [approvalId, card] of approvalCards) {
    if (!activeIds.has(approvalId) && !card.dataset.decided) {
      card.remove();
      approvalCards.delete(approvalId);
    }
  }
}

async function decideApproval(runId, approval, decision, status, approve, reject) {
  const approvalKey = $("approvalKey").value.trim();
  if (!approvalKey) {
    status.textContent = "输入单独的审批密钥后才能批准或拒绝。";
    status.className = "status error";
    return;
  }
  const prompt = decision === "approve"
    ? `批准 Agent 对 ${approval.path} 的这个 diff？`
    : `拒绝 Agent 对 ${approval.path} 的这个 diff？`;
  if (!window.confirm(prompt)) return;
  approve.disabled = true;
  reject.disabled = true;
  try {
    await requestJson(`/v1/agent/runs/${encodeURIComponent(runId)}/approvals/${encodeURIComponent(approval.approval_id)}`, {
      method: "POST",
      headers: { "X-Human-Approval-Key": approvalKey },
      body: JSON.stringify({ decision }),
    });
    const card = status.closest(".approval-card");
    if (card) card.dataset.decided = decision;
    status.textContent = decision === "approve" ? "你已批准此 diff。" : "你已拒绝此 diff。";
    status.className = "status ok";
  } catch (error) {
    status.textContent = error.message;
    status.className = "status error";
    approve.disabled = false;
    reject.disabled = false;
  }
}

async function pollRun(runId) {
  const startedAt = Date.now();
  while (Date.now() - startedAt < 20 * 60 * 1000) {
    const run = await requestJson(`/v1/agent/runs/${encodeURIComponent(runId)}`);
    renderPendingApprovals(run);
    setStatus("agentStatus", run.status === "awaiting_approval"
      ? "等待你逐次审阅并决定 diff……"
      : `Agent 运行中：${run.status} · ${run.model_calls} 次模型调用 · ${run.tool_calls} 次工具调用`);
    if (!new Set(["queued", "running", "awaiting_approval"]).has(run.status)) {
      return run;
    }
    await sleep(1000);
  }
  throw new Error(`等待任务超时。运行 ID：${runId}`);
}

async function streamRunProgress(runId) {
  const key = apiKey();
  const response = await fetch(`/v1/agent/runs/${encodeURIComponent(runId)}/events`, {
    headers: { "Authorization": `Bearer ${key}`, "X-User-ID": userId() },
  });
  if (!response.ok || !response.body) throw new Error(`进度流连接失败：HTTP ${response.status}`);
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const chunk = await reader.read();
    if (chunk.done) break;
    buffer += decoder.decode(chunk.value, { stream: true });
    const blocks = buffer.split("\n\n");
    buffer = blocks.pop() || "";
    for (const block of blocks) {
      const data = block.split("\n").find((line) => line.startsWith("data: "));
      if (!data) continue;
      try {
        const event = JSON.parse(data.slice(6));
        const labels = {
          run_started: "任务开始",
          workspace_loaded: "工作区已加载",
          approval_required: "等待人工审批",
          run_finished: event.status === "completed" ? "任务完成" : `任务结束：${event.status}`,
        };
        setStatus("agentStatus", labels[event.event] || `Agent：${event.event}`,
          event.event === "run_finished" && event.status === "completed" ? "ok" : "");
        const trace = $("agentTrace");
        const previous = trace.textContent ? `${trace.textContent}\n` : "";
        trace.textContent = `${previous}${JSON.stringify(event)}`;
      } catch (_) {}
    }
  }
}

function renderMemories(items) {
  const list = $("memoryList");
  list.replaceChildren();
  if (!items.length) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "此仓库还没有已批准的长期记忆。";
    list.append(empty);
    return;
  }
  for (const item of items) {
    const card = document.createElement("article");
    card.className = "memory-item";
    const title = document.createElement("h4");
    title.textContent = `${item.subject} · ${item.kind}`;
    const content = document.createElement("p");
    content.textContent = item.content;
    const meta = document.createElement("small");
    meta.textContent = `来源：${item.source} · 更新：${item.updated_at}`;
    const remove = document.createElement("button");
    remove.textContent = "撤回记忆";
    remove.addEventListener("click", async () => {
      if (!window.confirm(`确定撤回“${item.subject}”这条记忆吗？`)) return;
      try {
        await requestJson(`/v1/memory/${encodeURIComponent(item.id)}`, {
          method: "DELETE", headers: { "X-Memory-Confirmation": "REMOVE" },
        });
        setStatus("memoryStatus", "记忆已撤回。", "ok");
        await loadMemories();
      } catch (error) {
        setStatus("memoryStatus", error.message, "error");
      }
    });
    card.append(title, content, meta, remove);
    list.append(card);
  }
}

async function loadMemories() {
  try {
    const result = await requestJson("/v1/memory?limit=100");
    renderMemories(result.memories || []);
  } catch (error) {
    if (apiKey()) setStatus("memoryStatus", error.message, "error");
  }
}

async function saveMemory() {
  const payload = {
    kind: $("memoryKind").value,
    subject: $("memorySubject").value.trim(),
    source: $("memorySource").value.trim(),
    reason: $("memoryReason").value.trim(),
    content: $("memoryContent").value.trim(),
  };
  if (!payload.subject || !payload.source || !payload.reason || !payload.content) {
    setStatus("memoryStatus", "主题、来源、保存原因和内容都需要填写。", "error");
    return;
  }
  if (!window.confirm(`确认将“${payload.subject}”写入当前仓库的 SQLite 长期记忆吗？`)) return;
  const button = $("saveMemory");
  button.disabled = true;
  try {
    const result = await requestJson("/v1/memory", {
      method: "POST", headers: { "X-Memory-Confirmation": "SAVE" },
      body: JSON.stringify(payload),
    });
    $("memoryContent").value = "";
    $("memorySubject").value = "";
    $("memorySource").value = "";
    $("memoryReason").value = "";
    setStatus("memoryStatus", `已保存 ${result.memory.id.slice(0, 8)}。`, "ok");
    await loadMemories();
  } catch (error) {
    setStatus("memoryStatus", error.message, "error");
  } finally {
    button.disabled = false;
  }
}

graphSvg.addEventListener("wheel", (event) => {
  event.preventDefault();
  transform.scale = Math.max(0.55, Math.min(1.8, transform.scale * (event.deltaY < 0 ? 1.08 : 0.92)));
  const layer = $("graphLayer");
  if (layer) layer.setAttribute("transform", `translate(${transform.x}, ${transform.y}) scale(${transform.scale})`);
}, { passive: false });
graphSvg.addEventListener("pointerdown", (event) => {
  if (event.target.closest(".graph-node")) return;
  drag = { x: event.clientX, y: event.clientY, originX: transform.x, originY: transform.y };
  graphSvg.setPointerCapture(event.pointerId);
});
graphSvg.addEventListener("pointermove", (event) => {
  if (!drag) return;
  transform.x = drag.originX + event.clientX - drag.x;
  transform.y = drag.originY + event.clientY - drag.y;
  const layer = $("graphLayer");
  if (layer) layer.setAttribute("transform", `translate(${transform.x}, ${transform.y}) scale(${transform.scale})`);
});
graphSvg.addEventListener("pointerup", () => { drag = null; });
$("loadGraph").addEventListener("click", loadGraph);
$("runAgent").addEventListener("click", runAgent);
$("newConversation").addEventListener("click", newConversation);
$("refreshMemory").addEventListener("click", loadMemories);
$("saveMemory").addEventListener("click", saveMemory);
$("allowWebWrites").addEventListener("change", () => {
  $("approvalKey").hidden = !$("allowWebWrites").checked;
  if ($("allowWebWrites").checked) {
    setStatus("agentStatus", "本次允许提出修改请求。服务管理员还必须启用网页写入，且每个补丁都要单独审批。");
  }
});
$("apiKey").addEventListener("change", async () => {
  setStatus("connectionStatus", apiKey() ? "密钥已输入" : "等待连接");
  if (apiKey()) await loadMemories();
});
