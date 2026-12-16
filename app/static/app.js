/* ==========================================================================
   微店智能助手 · 前端交互（原生 JS，无框架）

   已对接的后端接口（阶段五）：
     GET  /api/stats
     GET  /api/exports/{id}/summary
     POST /api/exports/{id}/review/include
     GET  /api/exports/{id}/download?scope=processed|undelivered|combined

   前端使用、但后端尚未实现的接口（阶段六之后需补齐，契约见下）：
     POST /api/tasks/import                       # multipart: file
          → { "task_id": 1 }
     GET  /api/tasks/{task_id}
          → { task_id, import_batch_id, status, fail_reason, retry_count,
              split?: { orders: [...] }, export_id?: 1 }
     POST /api/tasks/{task_id}/split/confirm
          body: {"mode": "default"} 或
                {"mode": "confirm", "line_flags": {"订单号": {"0": true}}}
     GET  /api/exports
          → { "items": [{ export_id, import_batch_id, exported_at, operator,
                          task_status, processed_orders, undelivered_orders }] }
     GET  /api/exports/{id}/undelivered?status=未处理
          → { "items": [{ undelivered_id, order_no, product_name, product_model,
                          quantity, undelivered_type, undelivered_reason,
                          reply_script, confidence, undelivered_status,
                          severity? / decision_basis?.severity }] }
   ========================================================================== */

"use strict";

const API = "/api";
const TASK_STORAGE_KEY = "weidian.lastTaskId";

const STEPS = ["导入中", "校验中", "待拆单确认", "生成中", "完成"];

const STATUS_TEXT = {
  导入中: { title: "正在导入订单…", desc: "解析 Excel、完成字段映射并写入原始订单数据表。" },
  校验中: { title: "正在校验订单…", desc: "AI 正在检查地址电话软错误、拦截买家留言中的发货冲突。" },
  待拆单确认: { title: "等待拆单确认…", desc: "发现预售与现货混合订单，请确认拆单策略后继续。" },
  生成中: { title: "正在生成结果…", desc: "正在拆分订单、生成买家说明话术并写入结果表。" },
  完成: { title: "处理完成", desc: "处理后订单与未发货数据已生成，可前往导出记录下载或复核。" },
  失败: { title: "处理失败", desc: "任务执行中断，可重新投递任务ID重试。" },
};

const POLL = { min: 1000, max: 8000, factor: 1.6 };

const state = {
  file: null,
  taskId: null,
  task: null,
  lastStatus: null,
  lastProgress: null,
  pollTimer: null,
  pollDelay: POLL.min,
  polling: false,
  split: null,
  splitConfirmed: false,
  splitSubmitting: false,
  stats: null,
  records: [],
  recordsError: null,
  drawer: {
    exportId: null,
    items: [],
    selected: new Set(),
    loading: false,
    error: null,
  },
  aiAppend: {
    exportId: null,
    preview: null,
    loading: false,
  },
  insight: {
    exportId: null,
    loading: false,
    asking: false,
  },
  assistant: {
    mode: "append",
    exportId: null,
    tasks: [],
    insightLoadedFor: null,
    queryLoadedFor: null,
  },
  orderQuery: {
    exportId: null,
    page: 1,
    size: 20,
    total: 0,
    items: [],
    expanded: new Set(),
    loading: false,
  },
};

/* ------------------------------------------------------------------ */
/* 基础工具                                                            */
/* ------------------------------------------------------------------ */
const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[char]));
}

function formatDate(value) {
  if (!value) return "—";
  const date = new Date(String(value).replace(" ", "T"));
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleString("zh-CN", {
    year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit",
  });
}

function formatPercent(rate) {
  if (typeof rate !== "number" || Number.isNaN(rate)) return "—";
  return `${(rate * 100).toFixed(rate > 0 && rate < 0.1 ? 1 : 0)}%`;
}

function formatSize(bytes) {
  if (!bytes) return "0 KB";
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(2)} MB`;
}

function toast(message, type = "info", duration = 4200) {
  const stack = $("#toastStack");
  if (!stack) return;
  const node = document.createElement("div");
  node.className = `toast is-${type}`;
  node.innerHTML = `<span class="toast-dot"></span><span>${escapeHtml(message)}</span>`;
  stack.appendChild(node);
  setTimeout(() => {
    node.classList.add("is-leaving");
    setTimeout(() => node.remove(), 260);
  }, duration);
}

function setButtonLoading(button, loading) {
  if (!button) return;
  button.classList.toggle("is-loading", loading);
  button.disabled = loading;
}

async function api(path, options = {}) {
  const response = await fetch(API + path, options);
  const contentType = response.headers.get("content-type") || "";
  let data = null;
  if (contentType.includes("application/json")) {
    data = await response.json().catch(() => ({}));
  } else {
    data = await response.text();
  }
  if (!response.ok) {
    let detail = data;
    if (data && typeof data === "object") {
      detail = data.detail ?? data.message ?? JSON.stringify(data);
    }
    if (Array.isArray(detail)) {
      detail = detail.map((item) => item.msg || JSON.stringify(item)).join("；");
    }
    const error = new Error(detail || `请求失败（HTTP ${response.status}）`);
    error.status = response.status;
    error.data = data;
    throw error;
  }
  return data;
}

/* ------------------------------------------------------------------ */
/* 视图切换 / 导航                                                     */
/* ------------------------------------------------------------------ */
function showView(name) {
  $$(".view").forEach((view) => view.classList.remove("is-active"));
  const target = $(`#view-${name}`);
  if (target) target.classList.add("is-active");
  $$(".nav-btn").forEach((button) => {
    button.classList.toggle("is-active", button.dataset.view === name);
  });
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function setProgressNavEnabled(enabled) {
  const nav = $("#navProgress");
  if (nav) nav.disabled = !enabled;
}

/* ------------------------------------------------------------------ */
/* 上传页                                                              */
/* ------------------------------------------------------------------ */
function bindUpload() {
  const input = $("#fileInput");
  const dropzone = $("#dropzone");
  const browseBtn = $("#browseBtn");
  const clearBtn = $("#clearFileBtn");
  const startBtn = $("#startBtn");

  const openPicker = () => input.click();
  browseBtn.addEventListener("click", (event) => {
    event.stopPropagation();
    openPicker();
  });
  dropzone.addEventListener("click", openPicker);
  dropzone.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      openPicker();
    }
  });

  input.addEventListener("change", () => {
    if (input.files && input.files[0]) selectFile(input.files[0]);
  });

  ["dragenter", "dragover"].forEach((name) => {
    dropzone.addEventListener(name, (event) => {
      event.preventDefault();
      dropzone.classList.add("is-dragover");
    });
  });
  ["dragleave", "drop"].forEach((name) => {
    dropzone.addEventListener(name, (event) => {
      event.preventDefault();
      dropzone.classList.remove("is-dragover");
    });
  });
  dropzone.addEventListener("drop", (event) => {
    const file = event.dataTransfer?.files?.[0];
    if (file) selectFile(file);
  });

  clearBtn.addEventListener("click", (event) => {
    event.stopPropagation();
    state.file = null;
    input.value = "";
    $("#fileMeta").classList.add("is-hidden");
    $("#dropzone").classList.remove("is-hidden");
    updateStartButton();
  });

  startBtn.addEventListener("click", startProcessing);
}

function selectFile(file) {
  const name = file.name || "";
  if (!name.toLowerCase().endsWith(".xlsx")) {
    toast("仅支持 .xlsx 文件，请重新选择。", "error");
    return;
  }
  if (file.size > 30 * 1024 * 1024) {
    toast("文件超过 30MB，请拆分后再上传。", "error");
    return;
  }
  state.file = file;
  $("#fileName").textContent = name;
  $("#fileSize").textContent = formatSize(file.size);
  $("#fileMeta").classList.remove("is-hidden");
  $("#dropzone").classList.add("is-hidden");
  updateStartButton();
}

function updateStartButton() {
  const button = $("#startBtn");
  if (!button) return;
  if (button.classList.contains("is-loading")) return;
  button.disabled = !state.file;
}

function bindProductImport() {
  const button = $("#importProductsBtn");
  const input = $("#productFileInput");
  if (!button || !input) return;

  button.addEventListener("click", () => input.click());

  input.addEventListener("change", async () => {
    const file = input.files && input.files[0];
    if (!file) return;

    if (!file.name.toLowerCase().endsWith(".xlsx")) {
      toast("商品库仅支持 .xlsx 文件", "error");
      input.value = "";
      return;
    }
    if (file.size > 30 * 1024 * 1024) {
      toast("商品库文件超过 30MB，请拆分后再上传", "error");
      input.value = "";
      return;
    }

    const originalText = button.textContent;
    button.disabled = true;
    button.textContent = "导入中…";
    try {
      const form = new FormData();
      form.append("file", file);
      const result = await api("/products/import", {
        method: "POST",
        body: form,
      });
      const rows = Number(result.rows ?? 0);
      toast(`成功导入 ${rows} 条商品`, "success", 5000);
    } catch (error) {
      const message = error.status === 404
        ? "后端尚未提供商品库导入接口 POST /api/products/import"
        : error.message;
      toast(`商品库导入失败：${message}`, "error", 6000);
    } finally {
      button.disabled = false;
      button.textContent = originalText;
      input.value = "";
    }
  });
}

async function startProcessing() {
  if (!state.file) return;
  const button = $("#startBtn");
  setButtonLoading(button, true);
  try {
    const form = new FormData();
    form.append("file", state.file);
    const result = await api("/tasks/import", { method: "POST", body: form });
    const taskId = Number(result.task_id ?? result.taskId);
    if (!taskId) throw new Error("接口未返回任务ID");

    state.taskId = taskId;
    state.task = null;
    state.lastStatus = null;
    state.lastProgress = null;
    state.splitConfirmed = false;
    state.splitSubmitting = false;
    state.pollDelay = POLL.min;
    localStorage.setItem(TASK_STORAGE_KEY, String(taskId));
    setProgressNavEnabled(true);

    renderTaskShell(taskId);
    showView("progress");
    startPolling();
    toast("任务已提交，正在后台处理", "success");
  } catch (error) {
    const message = error.status === 404
      ? "后端尚未提供上传接口 POST /api/tasks/import"
      : error.message;
    toast(`上传失败：${message}`, "error");
  } finally {
    setButtonLoading(button, false);
    updateStartButton();
  }
}

/* ------------------------------------------------------------------ */
/* 进度页 + 指数退避轮询                                                */
/* ------------------------------------------------------------------ */
function bindProgress() {
  $("#backUploadBtn").addEventListener("click", () => showView("upload"));
  $("#retryTaskBtn")?.addEventListener("click", retryCurrentTask);
  $("#goRecordsBtn").addEventListener("click", () => {
    showView("records");
    loadRecords();
  });
  $("#goSplitBtn").addEventListener("click", () => {
    if (state.task) enterSplitView(state.task);
  });
}

async function retryCurrentTask() {
  if (!state.taskId) return;
  const button = $("#retryTaskBtn");
  if (button) {
    button.disabled = true;
    button.textContent = "投递中…";
  }
  try {
    const result = await api(`/tasks/${state.taskId}/retry`, { method: "POST" });
    toast(
      result.queued === false
        ? "重试请求已提交，但队列未确认，请检查 Redis"
        : "已重新投递失败任务，正在等待 Worker 处理",
      result.queued === false ? "info" : "success",
      5000
    );
    state.lastStatus = "失败";
    state.lastProgress = null;
    $("#failBox").classList.add("is-hidden");
    startPolling();
  } catch (error) {
    toast(`重试失败：${error.message}`, "error", 6000);
    if (button) {
      button.disabled = false;
      button.textContent = "重试任务";
    }
  }
}

function stopPolling(mode = "stopped") {
  if (state.pollTimer) {
    clearTimeout(state.pollTimer);
    state.pollTimer = null;
  }
  state.polling = false;
  const badge = $("#pollBadge");
  const text = $("#pollText");
  if (!badge || !text) return;
  badge.classList.remove("is-hidden");
  if (mode === "wait") {
    text.textContent = "等待确认";
    badge.style.opacity = "0.85";
  } else if (mode === "done") {
    text.textContent = "已完成";
    badge.style.opacity = "0.75";
  } else if (mode === "fail") {
    text.textContent = "已停止";
    badge.style.opacity = "0.75";
  } else if (mode === "error") {
    text.textContent = "重试中";
  } else {
    text.textContent = "已暂停";
    badge.style.opacity = "0.7";
  }
}

function startPolling() {
  stopPolling();
  state.polling = true;
  state.pollDelay = POLL.min;
  state.lastProgress = null;
  const text = $("#pollText");
  if (text) text.textContent = "轮询中";
  schedulePoll(0);
}

function schedulePoll(delay) {
  if (state.pollTimer) clearTimeout(state.pollTimer);
  state.pollTimer = setTimeout(pollOnce, delay);
}

async function pollOnce() {
  if (!state.taskId) return;
  const requestedTaskId = state.taskId;

  let task;
  try {
    task = await api(`/tasks/${requestedTaskId}`);
  } catch (error) {
    if (state.taskId !== requestedTaskId) return;
    if (error.status === 404) {
      stopPolling("fail");
      toast("后端尚未提供任务状态接口 GET /api/tasks/{task_id}", "error", 6000);
      return;
    }
    // 网络抖动：继续指数退避，不打断页面
    stopPolling("error");
    state.polling = true;
    state.pollDelay = Math.min(Math.round(state.pollDelay * POLL.factor), POLL.max);
    schedulePoll(state.pollDelay);
    console.warn("轮询失败：", error.message);
    return;
  }

  if (state.taskId !== requestedTaskId) return;

  const changed = task.status !== state.lastStatus;
  const progressChanged =
    Boolean(task.progress_msg) && task.progress_msg !== state.lastProgress;
  state.lastStatus = task.status;
  state.lastProgress = task.progress_msg || null;
  state.task = task;
  renderTask(task);

  if (task.status === "待拆单确认") {
    if (state.splitConfirmed) {
      // 已确认成功，等待 Worker 消费 resume 消息：留在进度页继续轮询，绝不回拆单确认页
      showView("progress");
      state.pollDelay = POLL.min;
      schedulePoll(state.pollDelay);
      return;
    }
    stopPolling("wait");
    await enterSplitView(task);
    return;
  }
  if (task.status === "完成") {
    stopPolling("done");
    toast("任务处理完成，可查看导出记录。", "success");
    if (state.splitConfirmed || $("#view-split")?.classList.contains("is-active")) {
      showView("records");
      await loadRecords();
    }
    return;
  }
  if (task.status === "失败") {
    stopPolling("fail");
    if ($("#view-split")?.classList.contains("is-active")) {
      showView("progress");
    }
    toast("任务失败，请查看失败原因后重新投递。", "error");
    return;
  }

  // 状态已离开“待拆单确认”：如果旧拆单界面还在显示，立即让位给进度页
  if ($("#view-split")?.classList.contains("is-active")) {
    showView("progress");
  }

  // 状态或进度变化时回到最快轮询，稳定时指数退避（1s → 1.6s → 2.56s … 封顶 8s）
  state.pollDelay = (changed || progressChanged)
    ? POLL.min
    : Math.min(Math.round(state.pollDelay * POLL.factor), POLL.max);
  schedulePoll(state.pollDelay);
}

function renderProgressMsg(task) {
  const box = $("#progressMsg");
  const text = $("#progressMsgText");
  if (!box || !text) return;
  const message = task && task.progress_msg;
  if (message) {
    text.textContent = message;
    box.classList.remove("is-hidden");
  } else {
    text.textContent = "";
    box.classList.add("is-hidden");
  }
}

function renderTaskShell(taskId) {
  $("#progressTitle").textContent = "正在处理订单…";
  $("#progressDesc").textContent = "任务已提交，正在等待后台 worker 领取。";
  $("#failBox").classList.add("is-hidden");
  $("#goSplitBtn").classList.add("is-hidden");
  $("#goRecordsBtn").classList.add("is-hidden");
  $("#taskMeta").textContent = `任务 #${taskId}`;
  renderProgressMsg(null);
  renderStepper("导入中");
}

function renderTask(task) {
  const status = task.status || "导入中";
  const waitingAfterSplitConfirm = status === "待拆单确认" && state.splitConfirmed;
  const meta = waitingAfterSplitConfirm
    ? { title: "拆单策略已确认…", desc: "正在等待 Worker 继续生成处理结果，请稍候。" }
    : (STATUS_TEXT[status] || { title: status, desc: "" });

  $("#progressTitle").textContent = meta.title;
  $("#progressDesc").textContent = meta.desc;
  $("#pollBadge").classList.remove("is-hidden");
  renderProgressMsg(task);

  const failBox = $("#failBox");
  if (status === "失败") {
    failBox.classList.remove("is-hidden");
    $("#failReason").textContent = task.fail_reason || "未知原因";
    const retryBtn = $("#retryTaskBtn");
    if (retryBtn) {
      retryBtn.disabled = false;
      retryBtn.textContent = "重试任务";
    }
  } else {
    failBox.classList.add("is-hidden");
  }

  renderStepper(status);

  const parts = [`任务 #${task.task_id ?? state.taskId}`];
  if (task.import_batch_id) parts.push(`批次 ${task.import_batch_id}`);
  if (typeof task.retry_count === "number" && task.retry_count > 0) {
    parts.push(`已重试 ${task.retry_count} 次`);
  }
  $("#taskMeta").textContent = parts.join(" · ");

  $("#goSplitBtn").classList.toggle(
    "is-hidden",
    status !== "待拆单确认" || state.splitConfirmed
  );
  $("#goRecordsBtn").classList.toggle("is-hidden", status !== "完成");
}

function renderStepper(status) {
  const stepper = $("#stepper");
  if (!stepper) return;
  const currentIndex = STEPS.indexOf(status);
  const failed = status === "失败";

  const html = STEPS.map((label, index) => {
    let className = "step";
    if (!failed && currentIndex >= 0) {
      if (index < currentIndex) className += " is-done";
      else if (index === currentIndex) className += " is-active";
    }
    if (failed && index === 0) className += " is-error";
    const dot = !failed && index < currentIndex ? "✓" : index + 1;
    return `
      <div class="${className}">
        <span class="step-dot">${dot}</span>
        <span class="step-label">${label}</span>
      </div>
      ${index < STEPS.length - 1
        ? `<span class="step-line ${!failed && index < currentIndex ? "is-done" : ""}"></span>`
        : ""}
    `;
  }).join("");

  stepper.innerHTML = html;
}

/* ------------------------------------------------------------------ */
/* 待拆单确认                                                          */
/* ------------------------------------------------------------------ */
async function enterSplitView(task) {
  if (!state.taskId) return;
  const requestedTaskId = state.taskId;
  let latest = task || state.task;
  try {
    latest = await api(`/tasks/${requestedTaskId}`);
  } catch (error) {
    if (state.taskId !== requestedTaskId) return;
    if (error.status === 404) {
      toast("后端尚未提供任务状态接口 GET /api/tasks/{task_id}", "error", 6000);
      return;
    }
    console.warn("进入拆单页前刷新任务状态失败：", error.message);
  }
  if (state.taskId !== requestedTaskId || !latest) return;

  state.task = latest;
  state.lastStatus = latest.status;
  state.lastProgress = latest.progress_msg || null;
  renderTask(latest);

  // 以最新 GET /tasks/{id} 状态为准：离开待拆单确认后绝不渲染确认页
  if (latest.status !== "待拆单确认") {
    if (latest.status === "完成") {
      stopPolling("done");
      toast("任务处理完成，已跳转到导出记录。", "success");
      showView("records");
      await loadRecords();
    } else if (latest.status === "失败") {
      stopPolling("fail");
      showView("progress");
      renderTask(latest);
      toast("任务失败，请查看失败原因后重新投递。", "error");
    } else {
      // 导入中 / 校验中 / 生成中
      showView("progress");
      state.pollDelay = POLL.min;
      if (state.polling) {
        schedulePoll(POLL.min);
      } else {
        startPolling();
      }
    }
    return;
  }

  if (state.splitConfirmed) {
    // 已确认但 Worker 尚未切换状态：留在进度页继续轮询，避免重新展示拆单确认页
    showView("progress");
    state.pollDelay = POLL.min;
    if (state.polling) {
      schedulePoll(POLL.min);
    } else {
      startPolling();
    }
    return;
  }

  const split = latest.split || state.split;
  if (split) {
    state.split = split;
    renderSplit(split);
    showView("split");
    return;
  }
  try {
    const data = await api(`/tasks/${requestedTaskId}/split`);
    if (state.taskId !== requestedTaskId) return;
    state.split = data;
    renderSplit(data);
    showView("split");
  } catch (error) {
    const message = error.status === 404
      ? "后端尚未提供拆单明细接口 GET /api/tasks/{task_id}/split"
      : error.message;
    toast(`加载拆单明细失败：${message}`, "error", 6000);
  }
}

function normalizeSplit(split) {
  if (!split) return [];
  if (Array.isArray(split.orders)) return split.orders;
  if (Array.isArray(split)) return split;
  return [];
}

function renderSplit(split) {
  if (!state.splitSubmitting) {
    [$("#defaultSplitBtn"), $("#confirmSplitBtn")].forEach((button) => {
      if (button) setButtonLoading(button, false);
    });
  }
  const orders = normalizeSplit(split);
  const list = $("#splitList");
  $("#splitCount").textContent = `${orders.length} 单`;

  if (!orders.length) {
    list.innerHTML = `<div class="empty"><div class="empty-icon">✅</div>
      <h3>没有待确认的混合订单</h3>
      <p>可以直接按默认策略继续，或返回进度页等待自动完成。</p></div>`;
    return;
  }

  list.innerHTML = orders.map((order) => {
    const lines = Array.isArray(order.lines) ? order.lines : [];
    const rows = lines.map((line) => `
      <tr class="split-row" data-order="${escapeHtml(order.order_no)}" data-index="${line.line_index}">
        <td>
          <label class="split-check">
            <input type="checkbox" ${line.is_presale ? "checked" : ""}>
            <span>按预售拆出</span>
          </label>
        </td>
        <td>
          <div>${escapeHtml(line.product_name || "—")}</div>
          <div class="line-reason">${escapeHtml(line.reason || "")}</div>
        </td>
        <td class="muted">${escapeHtml(line.product_model || "—")}</td>
        <td class="num">${escapeHtml(line.quantity ?? 1)}</td>
        <td>
          <span class="badge ${line.is_presale ? "badge-presale" : "badge-stock"}">
            ${line.is_presale ? "预售" : "现货"}
          </span>
        </td>
      </tr>
    `).join("");

    return `
      <article class="split-order">
        <div class="split-order-head">
          <div>
            <strong>订单 ${escapeHtml(order.order_no)}</strong>
            <p>${escapeHtml(order.summary || "预售 + 现货混合订单")}</p>
          </div>
          <span class="badge badge-type">${lines.length} 行商品</span>
        </div>
        <table class="split-table">
          <thead>
            <tr>
              <th style="width:150px">处理方式</th>
              <th>商品</th>
              <th>型号</th>
              <th style="width:70px">数量</th>
              <th style="width:80px">类型</th>
            </tr>
          </thead>
          <tbody>${rows}</tbody>
        </table>
      </article>
    `;
  }).join("");

  // 勾选状态变化时同步类型徽标
  $$(".split-row", list).forEach((row) => {
    const checkbox = $('input[type="checkbox"]', row);
    const badge = $(".badge", row);
    checkbox.addEventListener("change", () => {
      const presale = checkbox.checked;
      badge.className = `badge ${presale ? "badge-presale" : "badge-stock"}`;
      badge.textContent = presale ? "预售" : "现货";
    });
  });
}

function bindSplit() {
  $("#defaultSplitBtn").addEventListener("click", () => submitSplit("default"));
  $("#confirmSplitBtn").addEventListener("click", () => submitSplit("confirm"));
}

function enterProgressAfterSplitConfirm() {
  stopPolling();
  state.polling = true;
  state.pollDelay = POLL.min;
  state.lastProgress = null;
  const pollText = $("#pollText");
  if (pollText) pollText.textContent = "轮询中";
  showView("progress");
  const current = state.task || { task_id: state.taskId };
  renderTask({
    ...current,
    status: "待拆单确认",
    progress_msg: "拆单策略已确认，正在等待 Worker 继续处理…",
  });
}

async function syncTaskAfterSplitConfirm() {
  if (!state.taskId) return null;
  const requestedTaskId = state.taskId;
  const task = await api(`/tasks/${requestedTaskId}`);
  if (state.taskId !== requestedTaskId) return null;

  state.task = task;
  state.lastStatus = task.status;
  state.lastProgress = task.progress_msg || null;
  renderTask(task);

  if (task.status === "完成") {
    stopPolling("done");
    toast("任务处理完成，已跳转到导出记录。", "success");
    showView("records");
    await loadRecords();
    return task;
  }
  if (task.status === "失败") {
    stopPolling("fail");
    showView("progress");
    renderTask(task);
    toast("任务失败，请查看失败原因后重试。", "error");
    return task;
  }
  // 后端仍为“待拆单确认”（Worker 尚未消费 resume）或已进入校验中/生成中：
  // 留在进度页并继续轮询，绝不重新打开拆单确认页
  showView("progress");
  renderTask(task);
  state.polling = true;
  state.pollDelay = POLL.min;
  schedulePoll(state.pollDelay);
  return task;
}

async function submitSplit(mode) {
  if (!state.taskId || state.splitSubmitting) return;
  const buttons = [$("#defaultSplitBtn"), $("#confirmSplitBtn")];
  state.splitSubmitting = true;
  buttons.forEach((button) => setButtonLoading(button, true));

  let confirmed = false;
  let alreadyPastSplit = false;
  try {
    const payload = { mode };
    if (mode === "confirm") {
      const flags = {};
      $$(".split-row").forEach((row) => {
        const orderNo = row.dataset.order;
        const index = row.dataset.index;
        if (!flags[orderNo]) flags[orderNo] = {};
        flags[orderNo][index] = $('input[type="checkbox"]', row).checked;
      });
      payload.line_flags = flags;
    }

    try {
      await api(`/tasks/${state.taskId}/split/confirm`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      confirmed = true;
    } catch (error) {
      const message = String(error.message || "");
      // 后端已离开待拆单阶段（生成中/完成等）同样视为已确认成功，按最新状态跳转
      const treatedAsSuccess = error.status === 400
        && message.includes("不在待拆单确认阶段")
        && !message.includes("失败");
      if (treatedAsSuccess) {
        confirmed = true;
        alreadyPastSplit = true;
      } else {
        const friendly = error.status === 404
          ? "后端尚未提供拆单确认接口 POST /api/tasks/{task_id}/split/confirm"
          : message;
        throw new Error(friendly);
      }
    }
  } catch (error) {
    toast(`确认失败：${error.message}`, "error", 6000);
  } finally {
    state.splitSubmitting = false;
    if (!confirmed) {
      buttons.forEach((button) => setButtonLoading(button, false));
    }
  }

  if (!confirmed) return;

  state.splitConfirmed = true;
  toast(
    alreadyPastSplit
      ? "任务已进入后续阶段，正在同步最新状态…"
      : (mode === "default" ? "已按默认策略确认，处理继续" : "拆单结果已确认，处理继续"),
    "success"
  );
  enterProgressAfterSplitConfirm();
  try {
    await syncTaskAfterSplitConfirm();
  } catch (syncError) {
    console.warn("确认后刷新任务状态失败，将继续轮询：", syncError.message);
    state.polling = true;
    state.pollDelay = POLL.min;
    schedulePoll(POLL.min);
  }
}

/* ------------------------------------------------------------------ */
/* 记录页 + 统计                                                       */
/* ------------------------------------------------------------------ */
function bindRecords() {
  $("#refreshRecordsBtn").addEventListener("click", () => loadRecords(true));

  $("#recordsList").addEventListener("click", (event) => {
    const downloadBtn = event.target.closest("[data-download]");
    if (downloadBtn) {
      downloadExport(downloadBtn.dataset.exportId, downloadBtn.dataset.download);
      return;
    }
    const aiAppendBtn = event.target.closest("[data-ai-append]");
    if (aiAppendBtn) {
      openAssistant("append", Number(aiAppendBtn.dataset.aiAppend));
      return;
    }
    const insightBtn = event.target.closest("[data-insight]");
    if (insightBtn) {
      if (!insightBtn.disabled) {
        openAssistant("insight", Number(insightBtn.dataset.insight));
      }
      return;
    }
    const reviewBtn = event.target.closest("[data-review]");
    if (reviewBtn) openReviewDrawer(Number(reviewBtn.dataset.review));
  });
}

async function loadRecords(showToast = false) {
  const list = $("#recordsList");
  const empty = $("#recordsEmpty");
  list.innerHTML = `<div class="record-card"><span class="muted">加载中…</span></div>`;
  empty.classList.add("is-hidden");

  const [recordsResult, statsResult] = await Promise.allSettled([
    api("/exports"),
    api("/stats?days=14"),
  ]);

  if (statsResult.status === "fulfilled") {
    state.stats = statsResult.value;
    renderStats(state.stats);
  } else {
    console.warn("统计接口不可用：", statsResult.reason.message);
  }

  if (recordsResult.status === "fulfilled") {
    const data = recordsResult.value;
    state.records = Array.isArray(data) ? data : (data.items || []);
    state.recordsError = null;
    renderRecords(state.records);
    if (showToast) toast("导出记录已刷新", "success");
  } else {
    state.records = [];
    state.recordsError = recordsResult.reason;
    renderRecordsError(recordsResult.reason);
  }
}

function renderStats(stats) {
  $("#statIntercepted").textContent = stats.intercepted_total ?? "—";
  $("#statReversal").textContent = formatPercent(stats.reversal_rate);
  $("#statLowConf").textContent = formatPercent(stats.low_confidence_rate);

  const trend = Array.isArray(stats.misjudge_trend) ? stats.misjudge_trend : [];
  const total = trend.reduce((sum, point) => sum + (point.count || 0), 0);
  const max = Math.max(1, ...trend.map((point) => point.count || 0));
  const bars = $("#trendBars");
  bars.innerHTML = trend.map((point) => {
    const count = point.count || 0;
    const height = count === 0 ? 6 : Math.round(8 + (count / max) * 38);
    return `<span class="trend-bar ${count === 0 ? "is-zero" : ""}"
      style="height:${height}px" title="${escapeHtml(point.date)}：${count} 条"></span>`;
  }).join("");
  $("#trendNote").textContent = `近 ${stats.days || 14} 天合计 ${total} 条误判样本`;
}

function renderRecords(records) {
  const list = $("#recordsList");
  const empty = $("#recordsEmpty");

  if (!records.length) {
    list.innerHTML = "";
    empty.classList.remove("is-hidden");
    return;
  }
  empty.classList.add("is-hidden");

  list.innerHTML = records.map((record) => {
    const status = record.task_status || "完成";
    const statusClass = status === "完成" ? "badge-stock" : "badge-type";
    return `
      <article class="record-card">
        <div>
          <div class="record-title">
            导出记录 #${escapeHtml(record.export_id)}
            <span class="badge ${statusClass}">${escapeHtml(status)}</span>
          </div>
          <p class="record-sub">
            ${formatDate(record.exported_at)} · 批次 ${escapeHtml(record.import_batch_id)}
            · 操作人 ${escapeHtml(record.operator || "—")}
          </p>
          <div class="record-counts">
            <span>处理后 <b>${escapeHtml(record.processed_orders ?? 0)}</b> 单</span>
            <span>未发货 <b>${escapeHtml(record.undelivered_orders ?? 0)}</b> 单</span>
          </div>
        </div>
        <div class="record-actions">
          <button class="btn btn-ghost btn-sm" type="button"
            data-download="processed" data-export-id="${escapeHtml(record.export_id)}">待发货订单表导出</button>
          <button class="btn btn-ghost btn-sm" type="button"
            data-download="undelivered" data-export-id="${escapeHtml(record.export_id)}">拦截订单表导出</button>

          <button class="btn btn-primary btn-sm" type="button"
            data-review="${escapeHtml(record.export_id)}">复核</button>
        </div>
      </article>
    `;
  }).join("");

  // <button class="btn btn-ghost btn-sm" type="button"
  //   data-download="combined" data-export-id="${escapeHtml(record.export_id)}">双 Sheet</button>
}

function renderRecordsError(error) {
  const list = $("#recordsList");
  const empty = $("#recordsEmpty");
  list.innerHTML = "";
  empty.classList.remove("is-hidden");
  empty.innerHTML = `
    <div class="empty-icon">🛠️</div>
    <h3>暂时无法加载导出记录</h3>
    <p>${escapeHtml(error.message)}</p>
    <p class="muted small">后端尚未提供 <code>GET /api/exports</code> 列表接口。</p>
    <button class="btn btn-ghost" type="button" id="retryRecordsBtn">重试</button>
  `;
  const retry = $("#retryRecordsBtn");
  if (retry) retry.addEventListener("click", () => loadRecords(true));
}

async function downloadExport(exportId, scope) {
  const labels = { processed: "处理后订单", undelivered: "未发货订单", combined: "合并导出" };
  try {
    toast(`正在生成${labels[scope] || "Excel"}…`, "info", 1800);
    const response = await fetch(
      `${API}/exports/${encodeURIComponent(exportId)}/download?scope=${encodeURIComponent(scope)}`
    );
    if (!response.ok) {
      let detail = `HTTP ${response.status}`;
      try {
        const data = await response.json();
        detail = data.detail || detail;
      } catch (_) { /* ignore */ }
      throw new Error(detail);
    }

    const blob = await response.blob();
    let filename = `导出记录_${exportId}_${scope}.xlsx`;
    const disposition = response.headers.get("content-disposition") || "";
    const match = disposition.match(/filename\*=UTF-8''([^;]+)/i);
    if (match) {
      try { filename = decodeURIComponent(match[1]); } catch (_) { /* ignore */ }
    }

    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1200);
    toast(`已开始下载：${filename}`, "success");
  } catch (error) {
    toast(`下载失败：${error.message}`, "error");
  }
}

/* ------------------------------------------------------------------ */
/* 复核抽屉                                                            */
/* ------------------------------------------------------------------ */
function bindDrawer() {
  $("#closeDrawerBtn").addEventListener("click", closeReviewDrawer);
  $("#drawerOverlay").addEventListener("click", closeReviewDrawer);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && $("#reviewDrawer").classList.contains("is-open")) {
      closeReviewDrawer();
    }
  });

  $("#selectAllUndelivered").addEventListener("change", (event) => {
    const checked = event.target.checked;
    state.drawer.selected.clear();
    if (checked) {
      state.drawer.items.forEach((item) => {
        if (isIncludable(item)) state.drawer.selected.add(item.undelivered_id);
      });
    }
    syncDrawerSelection();
  });

  $("#undeliveredList").addEventListener("change", (event) => {
    const checkbox = event.target.closest('input[type="checkbox"]');
    if (!checkbox) return;
    const id = Number(checkbox.dataset.id);
    if (checkbox.checked) state.drawer.selected.add(id);
    else state.drawer.selected.delete(id);
    syncDrawerSelection();
  });

  $("#undeliveredList").addEventListener("click", async (event) => {
    const copyBtn = event.target.closest("[data-copy]");
    if (copyBtn) {
      event.preventDefault();
      event.stopPropagation();
      const text = copyBtn.dataset.copy || "";
      try {
        await navigator.clipboard.writeText(text);
        toast("话术已复制", "success", 1800);
      } catch (_) {
        toast("复制失败，请手动选择文本", "error");
      }
    }
  });

  $("#includeBtn").addEventListener("click", submitInclude);
}

function isCriticalAddress(item) {
  const severity = item.severity ?? item.decision_basis?.severity;
  return item.undelivered_type === "地址" && severity === "critical";
}

function isIncludable(item) {
  return item.undelivered_status === "未处理" && !isCriticalAddress(item);
}

function openReviewDrawer(exportId) {
  state.drawer.exportId = exportId;
  state.drawer.selected.clear();
  state.drawer.items = [];
  state.drawer.error = null;
  $("#drawerSub").textContent = `导出记录 #${exportId}`;
  $("#selectAllUndelivered").checked = false;
  $("#undeliveredList").innerHTML = `<div class="empty"><p>加载中…</p></div>`;
  $("#includeBtn").disabled = true;

  $("#drawerOverlay").classList.remove("is-hidden");
  requestAnimationFrame(() => $("#drawerOverlay").classList.add("is-open"));
  $("#reviewDrawer").classList.add("is-open");
  $("#reviewDrawer").setAttribute("aria-hidden", "false");
  document.body.style.overflow = "hidden";

  loadUndelivered();
}

function closeReviewDrawer() {
  $("#reviewDrawer").classList.remove("is-open");
  $("#reviewDrawer").setAttribute("aria-hidden", "true");
  $("#drawerOverlay").classList.remove("is-open");
  setTimeout(() => $("#drawerOverlay").classList.add("is-hidden"), 250);
  document.body.style.overflow = "";
}

async function loadUndelivered() {
  const exportId = state.drawer.exportId;
  if (!exportId) return;
  state.drawer.loading = true;
  try {
    const data = await api(`/exports/${exportId}/undelivered?status=未处理`);
    const items = Array.isArray(data) ? data : (data.items || []);
    state.drawer.items = items;
    state.drawer.error = null;
    renderUndelivered();
  } catch (error) {
    state.drawer.error = error;
    state.drawer.items = [];
    renderUndeliveredError(error);
  } finally {
    state.drawer.loading = false;
  }
}

function renderUndeliveredError(error) {
  $("#undeliveredList").innerHTML = `
    <div class="empty">
      <div class="empty-icon">🛠️</div>
      <h3>未发货数据加载失败</h3>
      <p>${escapeHtml(error.message)}</p>
      <p class="muted small">后端尚未提供
        <code>GET /api/exports/{id}/undelivered</code> 接口。</p>
    </div>
  `;
  $("#drawerSelected").textContent = "已选 0 条";
  $("#includeBtn").disabled = true;
}

function renderUndelivered() {
  const items = state.drawer.items;
  const container = $("#undeliveredList");

  if (!items.length) {
    container.innerHTML = `
      <div class="empty">
        <div class="empty-icon">🎉</div>
        <h3>没有待复核的未发货订单</h3>
        <p>该导出记录下的拦截项已全部处理。</p>
      </div>
    `;
    $("#drawerSelected").textContent = "已选 0 条";
    $("#includeBtn").disabled = true;
    return;
  }

  container.innerHTML = items.map((item) => {
    const includable = isIncludable(item);
    const checked = state.drawer.selected.has(item.undelivered_id);
    const confidence = item.confidence == null
      ? "—"
      : `${Math.round(Number(item.confidence) * 100)}%`;
    const excludedReason = isCriticalAddress(item)
      ? "地址明显错误，标红不可纳入"
      : (item.undelivered_status !== "未处理" ? "该行已处理" : "");

    return `
      <label class="undelivered-item ${includable ? "" : "is-excluded"}">
        <input type="checkbox" data-id="${escapeHtml(item.undelivered_id)}"
          ${checked ? "checked" : ""} ${includable ? "" : "disabled"}>
        <div class="ud-main">
          <div class="ud-title">
            <span class="badge badge-type">${escapeHtml(item.undelivered_type || "未发货")}</span>
            订单 ${escapeHtml(item.order_no || "—")}
            ${excludedReason ? `<span class="badge badge-danger">${escapeHtml(excludedReason)}</span>` : ""}
          </div>
          <div class="ud-product">
            ${escapeHtml(item.product_name || "—")}
            ${item.product_model ? ` · ${escapeHtml(item.product_model)}` : ""}
            · ${escapeHtml(item.quantity ?? 1)} 件
          </div>
          <p class="ud-reason">${escapeHtml(item.undelivered_reason || "—")}</p>
          ${item.thought
            ? `<p class="ud-thought">AI 推理：${escapeHtml(item.thought)}</p>`
            : ""}
          <div class="ud-meta">
            <span>置信度 ${confidence}</span>
            ${item.reply_script
              ? `<button type="button" class="link copy-btn" data-copy="${escapeHtml(item.reply_script)}">复制话术</button>`
              : ""}
          </div>
          ${item.reply_script
            ? `<pre class="ud-script">${escapeHtml(item.reply_script)}</pre>`
            : ""}
        </div>
      </label>
    `;
  }).join("");

  syncDrawerSelection();
}

function syncDrawerSelection() {
  const includables = state.drawer.items.filter(isIncludable);
  const selectedCount = state.drawer.selected.size;

  $("#drawerSelected").textContent = `已选 ${selectedCount} 条`;
  const button = $("#includeBtn");
  button.disabled = selectedCount === 0 || state.drawer.loading;
  button.textContent = selectedCount
    ? `纳入处理后订单（${selectedCount}）`
    : "纳入处理后订单";

  const selectAll = $("#selectAllUndelivered");
  const allSelected = includables.length > 0 && selectedCount === includables.length;
  selectAll.checked = allSelected;
  selectAll.indeterminate = selectedCount > 0 && selectedCount < includables.length;

  $$("#undeliveredList input[type='checkbox']").forEach((checkbox) => {
    const id = Number(checkbox.dataset.id);
    if (!checkbox.disabled) checkbox.checked = state.drawer.selected.has(id);
  });
}

async function submitInclude() {
  const ids = Array.from(state.drawer.selected);
  if (!ids.length) return;
  const exportId = state.drawer.exportId;
  const button = $("#includeBtn");
  button.disabled = true;

  try {
    const result = await api(`/exports/${exportId}/review/include`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ undelivered_ids: ids }),
    });

    const included = result.included ?? 0;
    const merged = result.merged ?? 0;
    const created = result.created ?? 0;
    toast(
      `已纳入 ${included} 单，其中 ${merged} 单与既有订单合并` +
      (created ? `，新建 ${created} 单` : ""),
      "success",
      5000
    );

    state.drawer.selected.clear();
    await loadUndelivered();
    await loadRecords();
  } catch (error) {
    toast(`纳入失败：${error.message}`, "error");
  } finally {
    button.disabled = state.drawer.selected.size === 0;
  }
}

/* ------------------------------------------------------------------ */
/* 初始化                                                              */
/* ------------------------------------------------------------------ */
function bindGlobalNavigation() {
  document.addEventListener("click", (event) => {
    const target = event.target.closest("[data-view]");
    if (!target) return;
    const view = target.dataset.view;
    if (view === "progress" && !state.taskId) {
      toast("还没有进行中的任务，请先上传订单。", "info");
      return;
    }
    showView(view);
    if (view === "records") loadRecords();
  });
}

async function restoreLastTask() {
  const saved = localStorage.getItem(TASK_STORAGE_KEY);
  if (!saved) return;
  const taskId = Number(saved);
  if (!taskId) return;

  state.taskId = taskId;
  state.splitConfirmed = false;
  state.splitSubmitting = false;
  setProgressNavEnabled(true);

  try {
    const task = await api(`/tasks/${taskId}`);
    state.task = task;
    state.lastStatus = task.status;
    state.lastProgress = task.progress_msg || null;
    renderTask(task);
    showView("progress");

    if (task.status === "待拆单确认") {
      stopPolling("wait");
      await enterSplitView(task);
    } else if (task.status === "完成" || task.status === "失败") {
      stopPolling(task.status === "完成" ? "done" : "fail");
    } else {
      startPolling();
    }
  } catch (_) {
    // 后端任务接口未就绪时保持上传页
  }
}

/* ------------------------------------------------------------------ */
/* 智能问数（只读抽屉）                                                 */
/* ------------------------------------------------------------------ */
const INSIGHT_METRIC_LABELS = {
  total_orders: "总单数",
  processed_orders: "处理后订单",
  undelivered_orders: "未发货订单",
  intercept_rate: "拦截率",
  included_orders: "复核纳入",
  undelivered_by_type: "拦截分布",
  top_products_by_qty: "按件数 Top 商品",
  top_products_by_orders: "按订单数 Top 商品",
  presale_ratio: "预售占比",
  merged_orders: "同单多件合并",
  region_top: "地区 Top",
  gift_batches: "AI 追加批次",
  gift_total_items: "AI 赠品总件数",
  revoked_orders: "AI 撤销单数",
  low_confidence_orders: "低置信度/存疑",
  undelivered_reason_top: "未发原因 Top",
  misjudge_samples: "误判样本",
};

const INSIGHT_COLUMN_LABELS = {
  dimension: "维度",
  name: "名称",
  type: "类型",
  count: "数量",
  full_name: "商品",
  product_name: "商品名称",
  product_model: "型号",
  quantity: "件数",
  order_count: "订单数",
};

function bindInsightDrawer() {
  $("#insightAskBtn")?.addEventListener("click", askInsightQuestion);
  $("#insightQuestion")?.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
      event.preventDefault();
      askInsightQuestion();
    }
  });
  $("#insightChips")?.addEventListener("click", (event) => {
    const chip = event.target.closest("[data-question]");
    if (!chip || chip.disabled) return;
    $("#insightQuestion").value = chip.dataset.question || "";
    askInsightQuestion();
  });
}

function openInsightDrawer(exportId) {
  openAssistant("insight", Number(exportId));
}

function closeInsightDrawer() {
  closeAssistant();
}

function bindAssistant() {
  const overlay = $("#assistantOverlay");
  if (!overlay) return;

  $("#openAssistantBtn")?.addEventListener("click", () => openAssistant("append"));
  $("#closeAssistantBtn")?.addEventListener("click", closeAssistant);
  overlay.addEventListener("click", (event) => {
    if (event.target === overlay) closeAssistant();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !overlay.classList.contains("is-hidden")) {
      closeAssistant();
    }
  });
  $("#assistantTaskSelect")?.addEventListener("change", (event) => {
    const id = Number(event.target.value);
    selectAssistantTask(id || null);
  });
  $(".assistant-tabs")?.addEventListener("click", (event) => {
    const tab = event.target.closest("[data-assistant-mode]");
    if (!tab) return;
    setAssistantMode(tab.dataset.assistantMode);
  });
  $("#orderQueryTableBody")?.addEventListener("click", (event) => {
    const button = event.target.closest("[data-query-toggle]");
    if (!button) return;
    toggleOrderQueryRow(Number(button.dataset.queryToggle));
  });
  $("#orderQueryPager")?.addEventListener("click", (event) => {
    const button = event.target.closest("[data-query-page]");
    if (!button || button.disabled) return;
    const page = Number(button.dataset.queryPage);
    if (!page) return;
    loadOrderQueryPage(state.assistant.exportId, page);
  });
}

async function openAssistant(mode = "append", preferredExportId = null) {
  const overlay = $("#assistantOverlay");
  if (!overlay) return;
  state.assistant.mode = ["append", "insight", "query"].includes(mode) ? mode : "append";
  state.assistant.exportId = null;
  state.assistant.tasks = [];
  state.assistant.insightLoadedFor = null;
  state.assistant.queryLoadedFor = null;
  updateAssistantTabs();
  resetAssistantPanes(null);
  setAssistantEnabled(false);
  showAssistantEmpty(true);

  const select = $("#assistantTaskSelect");
  select.disabled = true;
  select.innerHTML = `<option value="">正在加载导出任务…</option>`;
  overlay.classList.remove("is-hidden");
  overlay.setAttribute("aria-hidden", "false");
  document.body.style.overflow = "hidden";

  await loadAssistantTasks();
  if (!state.assistant.tasks.length) {
    showAssistantEmpty(true);
    return;
  }
  showAssistantEmpty(false);
  let selectedId = state.assistant.tasks[0].export_id;
  if (preferredExportId) {
    const found = state.assistant.tasks.find(
      (item) => Number(item.export_id) === Number(preferredExportId)
    );
    if (found) selectedId = found.export_id;
  }
  select.value = String(selectedId);
  selectAssistantTask(selectedId);
  if (state.assistant.mode === "append") {
    setTimeout(() => $("#aiInstruction")?.focus(), 100);
  }
}

function closeAssistant() {
  $("#assistantOverlay").classList.add("is-hidden");
  $("#assistantOverlay").setAttribute("aria-hidden", "true");
  document.body.style.overflow = "";
}

async function loadAssistantTasks() {
  const select = $("#assistantTaskSelect");
  try {
    const data = await api("/exports");
    const all = Array.isArray(data) ? data : (data.items || []);
    const tasks = all
      .filter((item) => (item.task_status || "") === "完成")
      .sort((a, b) => {
        const timeA = new Date(String(a.exported_at || "").replace(" ", "T")).getTime();
        const timeB = new Date(String(b.exported_at || "").replace(" ", "T")).getTime();
        if (!Number.isNaN(timeA) && !Number.isNaN(timeB) && timeA !== timeB) {
          return timeB - timeA;
        }
        return Number(b.export_id) - Number(a.export_id);
      });
    state.assistant.tasks = tasks;
    if (!tasks.length) {
      select.disabled = true;
      select.innerHTML = `<option value="">暂无已完成导出记录</option>`;
      return;
    }
    select.disabled = false;
    select.innerHTML = `<option value="">请选择导出任务（共 ${tasks.length} 条已完成）</option>` + tasks.map((item) => {
      const label = `#${item.export_id} · ${formatDate(item.exported_at)} · 处理后 ${item.processed_orders ?? 0} 单 / 未发货 ${item.undelivered_orders ?? 0} 单`;
      return `<option value="${escapeHtml(item.export_id)}">${escapeHtml(label)}</option>`;
    }).join("");
  } catch (error) {
    state.assistant.tasks = [];
    select.disabled = true;
    select.innerHTML = `<option value="">加载失败</option>`;
    toast(`加载导出任务失败：${error.message}`, "error", 5000);
  }
}

function showAssistantEmpty(show) {
  $("#assistantEmpty")?.classList.toggle("is-hidden", !show);
  $("#assistantPanes")?.classList.toggle("is-hidden", show);
  const hint = $("#assistantTaskHint");
  if (hint) {
    hint.textContent = show ? "请选择一条已完成的导出记录" : "仅列出已完成导出记录";
  }
}

function updateAssistantTabs() {
  $$(".assistant-tab").forEach((tab) => {
    const active = tab.dataset.assistantMode === state.assistant.mode;
    tab.classList.toggle("is-active", active);
    tab.setAttribute("aria-selected", active ? "true" : "false");
  });
  $$(".assistant-pane").forEach((pane) => {
    pane.classList.toggle("is-active", pane.dataset.pane === state.assistant.mode);
  });
}

function setAssistantMode(mode) {
  if (!["append", "insight", "query"].includes(mode)) return;
  state.assistant.mode = mode;
  updateAssistantTabs();
  const exportId = state.assistant.exportId;
  if (exportId) ensureModeLoaded(mode, exportId);
}

function ensureModeLoaded(mode, exportId) {
  if (!exportId) return;
  if (mode === "insight") {
    if (Number(state.assistant.insightLoadedFor) !== Number(exportId)) {
      state.assistant.insightLoadedFor = exportId;
      loadInsightPreset(exportId);
    }
  } else if (mode === "query") {
    if (Number(state.assistant.queryLoadedFor) !== Number(exportId)) {
      state.assistant.queryLoadedFor = exportId;
      loadOrderQueryPage(exportId, 1);
    }
  }
}

function selectAssistantTask(exportId) {
  const id = exportId ? Number(exportId) : null;
  if (!id) {
    state.assistant.exportId = null;
    resetAssistantPanes(null);
    setAssistantEnabled(false);
    showAssistantEmpty(true);
    return;
  }
  state.assistant.exportId = id;
  state.assistant.insightLoadedFor = null;
  state.assistant.queryLoadedFor = null;
  resetAssistantPanes(id);
  setAssistantEnabled(true);
  showAssistantEmpty(false);
  const select = $("#assistantTaskSelect");
  if (select && String(select.value) !== String(id)) {
    select.value = String(id);
  }
  ensureModeLoaded(state.assistant.mode, id);
}

function resetAssistantPanes(exportId) {
  resetAiAppendPane(exportId);
  state.insight.exportId = exportId || null;
  state.insight.loading = false;
  state.insight.asking = false;
  const question = $("#insightQuestion");
  if (question) question.value = "";
  const answers = $("#insightAnswerList");
  if (answers) answers.innerHTML = "";
  const preset = $("#insightPreset");
  if (preset) {
    preset.innerHTML = exportId
      ? `<div class="insight-loading">正在加载预设分析…</div>`
      : "";
  }
  resetOrderQuery(exportId || null);
}

function setAssistantEnabled(enabled) {
  ["aiInstruction", "aiPreviewBtn", "aiRevokeBtn", "insightQuestion", "insightAskBtn"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.disabled = !enabled;
  });
  $$("#insightChips .insight-chip").forEach((chip) => {
    chip.disabled = !enabled;
  });
  const confirmBtn = $("#aiConfirmBtn");
  if (confirmBtn) {
    confirmBtn.disabled = !enabled || !state.aiAppend.preview;
  }
  const panes = $("#assistantPanes");
  if (panes) panes.classList.toggle("is-disabled", !enabled);
}

async function loadInsightPreset(exportId) {
  state.insight.loading = true;
  try {
    const data = await api(`/exports/${encodeURIComponent(exportId)}/insight`);
    if (Number(state.insight.exportId) !== Number(exportId)) return;
    renderInsightPreset(data);
  } catch (error) {
    if (Number(state.insight.exportId) !== Number(exportId)) return;
    if (Number(state.assistant.insightLoadedFor) === Number(exportId)) {
      state.assistant.insightLoadedFor = null;
    }
    $("#insightPreset").innerHTML = `
      <div class="insight-error">预设分析加载失败：${escapeHtml(error.message)}</div>`;
  } finally {
    state.insight.loading = false;
  }
}

function renderInsightPreset(data) {
  const overview = data.overview || {};
  const types = data.undelivered_by_type || {};
  const gift = data.gift || {};
  const exceptions = data.exceptions || {};
  const regions = data.regions || {};
  const percent = (value) => `${(Number(value || 0) * 100).toFixed(1)}%`;
  const typeKeys = ["地址", "留言", "拆单", "存疑"];

  const productList = (rows) => {
    if (!Array.isArray(rows) || !rows.length) {
      return `<div class="muted small">暂无商品数据</div>`;
    }
    return rows.map((item) => {
      const productName = item.product_name || item.full_name || "—";
      const productModel = item.product_model || "";
      const fullName = item.full_name || (productModel ? `${productName}(${productModel})` : productName);
      return `
        <div class="insight-product-row">
          <div class="insight-product-info" title="${escapeHtml(fullName)}">
            ${productModel ? `<span class="insight-product-model">${escapeHtml(productModel)}</span>` : ""}
            <div class="insight-product-title">${escapeHtml(productName)}</div>
          </div>
          <span class="insight-product-value">${escapeHtml(item.quantity)} 件 / ${escapeHtml(item.order_count)} 单</span>
        </div>`;
    }).join("");
  };

  const regionList = (rows) => {
    if (!Array.isArray(rows) || !rows.length) {
      return `<div class="muted small">暂无数据</div>`;
    }
    return rows.map((item) => `
      <div class="insight-rank-row">
        <span class="insight-rank-name">${escapeHtml(item.name || "未知")}</span>
        <span class="insight-rank-value">${escapeHtml(item.count)} 单</span>
      </div>`).join("");
  };

  const reasonList = (rows) => {
    if (!Array.isArray(rows) || !rows.length) {
      return `<div class="muted small">暂无未发原因</div>`;
    }
    return `<div class="insight-reason-list">
      ${rows.map((item) => `
        <div class="insight-reason-row">
          <span>${escapeHtml(item.name || "未知")}</span>
          <b>${escapeHtml(item.count)} 条</b>
        </div>`).join("")}
    </div>`;
  };

  $("#insightPreset").innerHTML = `
    <div class="insight-stats">
      <div class="insight-stat"><span>总单数</span><strong>${escapeHtml(overview.total_orders ?? 0)}</strong></div>
      <div class="insight-stat"><span>处理后</span><strong>${escapeHtml(overview.processed_orders ?? 0)}</strong></div>
      <div class="insight-stat"><span>未发货</span><strong>${escapeHtml(overview.undelivered_orders ?? 0)}</strong></div>
      <div class="insight-stat"><span>拦截率</span><strong>${escapeHtml(percent(overview.intercept_rate))}</strong></div>
      <div class="insight-stat"><span>复核纳入</span><strong>${escapeHtml(overview.included_orders ?? 0)}</strong></div>
    </div>
    <div class="insight-card-grid">
      <div class="insight-card">
        <div class="insight-card-title">拦截分布</div>
        <div class="insight-type-grid">
          ${typeKeys.map((name) => `
            <div class="insight-type-item">
              <span>${escapeHtml(name)}</span>
              <b>${escapeHtml(types[name] ?? 0)}</b>
            </div>`).join("")}
        </div>
      </div>
      <div class="insight-card">
        <div class="insight-card-title">AI 追加赠品</div>
        <div class="insight-mini-stats">
          <div><span>追加批次</span><b>${escapeHtml(gift.batches ?? 0)}</b></div>
          <div><span>赠品总件数</span><b>${escapeHtml(gift.total_items ?? 0)}</b></div>
          <div><span>撤销</span><b>${escapeHtml(gift.revoked_orders ?? 0)}</b></div>
        </div>
      </div>
      <div class="insight-card insight-card-wide">
        <div class="insight-card-title">
          商品维度
          <span class="insight-card-sub">预售占比 ${escapeHtml(percent(data.presale_ratio))} · 同单多件合并 ${escapeHtml(data.merged_orders ?? 0)} 单</span>
        </div>
        <div class="insight-two-col">
          <div>
            <div class="insight-sub-title">按件数 Top</div>
            ${productList(data.top_products_by_qty)}
          </div>
          <div>
            <div class="insight-sub-title">按订单数 Top</div>
            ${productList(data.top_products_by_orders)}
          </div>
        </div>
      </div>
      <div class="insight-card insight-card-wide">
        <div class="insight-card-title">地区 Top</div>
        <div class="insight-two-col">
          <div>
            <div class="insight-sub-title">省份</div>
            ${regionList(regions.provinces)}
          </div>
          <div>
            <div class="insight-sub-title">城市</div>
            ${regionList(regions.cities)}
          </div>
        </div>
      </div>
      <div class="insight-card insight-card-wide">
        <div class="insight-card-title">异常</div>
        <div class="insight-mini-stats">
          <div><span>低置信度</span><b>${escapeHtml(exceptions.low_confidence_orders ?? 0)}</b></div>
          <div><span>存疑</span><b>${escapeHtml(exceptions.doubt_orders ?? 0)}</b></div>
          <div><span>误判样本</span><b>${escapeHtml(exceptions.misjudge_samples ?? 0)}</b></div>
        </div>
        ${reasonList(exceptions.reason_top)}
      </div>
    </div>`;
}

function appendInsightBubble(role, html) {
  const list = $("#insightAnswerList");
  if (!list) return null;
  const row = document.createElement("div");
  row.className = `assistant-bubble-row insight-answer-bubble${role === "user" ? " is-user" : ""}`;
  const avatar = role === "user" ? "👤" : "🤖";
  row.innerHTML = `
    <span class="assistant-bubble-avatar" aria-hidden="true">${avatar}</span>
    <div class="assistant-bubble-card">${html}</div>`;
  list.appendChild(row);
  row.scrollIntoView({ behavior: "smooth", block: "nearest" });
  return row;
}

async function askInsightQuestion() {
  const exportId = state.insight.exportId;
  const input = $("#insightQuestion");
  const question = input ? input.value.trim() : "";
  if (!exportId || state.insight.asking) return;
  if (!question) {
    toast("请先输入问题", "info", 2500);
    input?.focus();
    return;
  }

  state.insight.asking = true;
  const button = $("#insightAskBtn");
  if (button) {
    button.disabled = true;
    button.textContent = "查询中…";
  }
  appendInsightBubble("user", `<p class="insight-user-question">${escapeHtml(question)}</p>`);
  const loadingRow = appendInsightBubble(
    "assistant",
    `<div class="insight-loading">正在分析问题并聚合数据…</div>`
  );

  try {
    const result = await api(`/exports/${encodeURIComponent(exportId)}/ask`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question }),
    });
    loadingRow?.remove();
    if (Number(state.insight.exportId) !== Number(exportId)) return;
    renderInsightAnswer(result);
    if (input) input.value = "";
  } catch (error) {
    loadingRow?.remove();
    if (Number(state.insight.exportId) === Number(exportId)) {
      appendInsightBubble(
        "assistant",
        `<div class="insight-answer-error">${escapeHtml(error.message)}</div>`
      );
    }
  } finally {
    state.insight.asking = false;
    if (button) {
      button.textContent = "提问";
      button.disabled = !state.assistant.exportId;
    }
  }
}

function renderInsightAnswer(result) {
  const metrics = result.metrics || {};
  const cards = [];

  Object.entries(metrics).forEach(([key, value]) => {
    if (typeof value === "number") {
      const isRate = key === "intercept_rate" || key === "presale_ratio";
      const shown = isRate ? `${(value * 100).toFixed(1)}%` : value;
      cards.push(`
        <div class="insight-metric-card">
          <span>${escapeHtml(INSIGHT_METRIC_LABELS[key] || key)}</span>
          <strong>${escapeHtml(shown)}</strong>
        </div>`);
    } else if (
      key === "undelivered_by_type"
      && value && typeof value === "object" && !Array.isArray(value)
    ) {
      const items = Object.entries(value).map(([name, count]) => `
        <div class="insight-type-item"><span>${escapeHtml(name)}</span><b>${escapeHtml(count)}</b></div>
      `).join("");
      cards.push(`
        <div class="insight-metric-card insight-metric-wide">
          <span>${escapeHtml(INSIGHT_METRIC_LABELS[key] || key)}</span>
          <div class="insight-type-grid">${items}</div>
        </div>`);
    }
  });

  const onlyTypeMetric = Object.keys(metrics).length === 1 && "undelivered_by_type" in metrics;
  const tableHtml = (!onlyTypeMetric && Array.isArray(result.table) && result.table.length)
    ? renderInsightTable(result.table)
    : "";

  const content = `
    <div class="insight-answer-head">
      <strong>结论</strong>
      ${result.cached ? `<span class="insight-cache-badge">缓存命中</span>` : ""}
    </div>
    <p class="insight-answer-text">${escapeHtml(result.answer || "")}</p>
    ${cards.length ? `<div class="insight-metric-grid">${cards.join("")}</div>` : ""}
    ${tableHtml}
    <div class="insight-readonly-note">只读统计 · 不修改任何订单数据</div>`;
  appendInsightBubble("assistant", content);
}

function renderInsightTable(rows) {
  const columns = [];
  rows.forEach((row) => {
    if (row && typeof row === "object") {
      Object.keys(row).forEach((key) => {
        if (!columns.includes(key)) columns.push(key);
      });
    }
  });
  if (!columns.length) return "";

  // 列去重：已有 商品名称 + 型号 分列时隐藏重复的“商品(full_name)”列；
  // 若明细表只有“商品”列，没有分列的型号，则保留“商品”列。
  const hasSplitProductColumns = (
    columns.includes("product_name") && columns.includes("product_model")
  );
  const displayColumns = (
    hasSplitProductColumns
      ? columns.filter((col) => col !== "full_name")
      : columns
  );

  const cellText = (value, column) => {
    if (column === "dimension") {
      if (value === "province") return "省份";
      if (value === "city") return "城市";
    }
    if (value === null || value === undefined) return "—";
    if (Array.isArray(value)) return value.join("、");
    if (typeof value === "object") return JSON.stringify(value);
    return String(value);
  };

  const renderCell = (value, column) => {
    const text = cellText(value, column);
    if (column === "product_model" && value) {
      return `<span class="insight-model-badge">${escapeHtml(text)}</span>`;
    }
    return escapeHtml(text);
  };

  return `
    <div class="insight-table-wrap">
      <table class="insight-table">
        <thead>
          <tr>${displayColumns.map((col) => `<th>${escapeHtml(INSIGHT_COLUMN_LABELS[col] || col)}</th>`).join("")}</tr>
        </thead>
        <tbody>
          ${rows.map((row) => `
            <tr>${displayColumns.map((col) => `<td>${renderCell(row[col], col)}</td>`).join("")}</tr>
          `).join("")}
        </tbody>
      </table>
    </div>`;
}

/* ------------------------------------------------------------------ */
/* 订单查询（只读分页）                                                 */
/* ------------------------------------------------------------------ */
function resetOrderQuery(exportId) {
  state.orderQuery = {
    exportId: exportId || null,
    page: 1,
    size: 20,
    total: 0,
    items: [],
    expanded: new Set(),
    loading: false,
  };
  const body = $("#orderQueryTableBody");
  if (body) body.innerHTML = "";
  const empty = $("#orderQueryEmpty");
  if (empty) empty.classList.add("is-hidden");
  const pager = $("#orderQueryPager");
  if (pager) pager.innerHTML = "";
  const meta = $("#orderQueryMeta");
  if (meta) {
    meta.textContent = exportId
      ? `导出记录 #${exportId} · 处理后 — 单`
      : "导出记录 #— · 处理后 0 单";
  }
}

async function loadOrderQueryPage(exportId, page = 1) {
  if (!exportId) return;
  if (Number(state.orderQuery.exportId) !== Number(exportId)) {
    resetOrderQuery(exportId);
  }
  const query = state.orderQuery;
  query.loading = true;
  const body = $("#orderQueryTableBody");
  if (body) {
    body.innerHTML = `<tr><td colspan="8" class="query-loading-cell">加载中…</td></tr>`;
  }
  $("#orderQueryEmpty")?.classList.add("is-hidden");

  try {
    const data = await api(
      `/exports/${encodeURIComponent(exportId)}/processed-orders?page=${encodeURIComponent(page)}&size=${encodeURIComponent(query.size)}`
    );
    if (Number(state.orderQuery.exportId) !== Number(exportId)) return;
    state.orderQuery.page = Number(data.page || page);
    state.orderQuery.total = Number(data.total || 0);
    state.orderQuery.items = Array.isArray(data.items) ? data.items : [];
    state.orderQuery.expanded = new Set();
    renderOrderQuery();
  } catch (error) {
    if (Number(state.orderQuery.exportId) !== Number(exportId)) return;
    if (Number(state.assistant.queryLoadedFor) === Number(exportId)) {
      state.assistant.queryLoadedFor = null;
    }
    if (body) body.innerHTML = "";
    const empty = $("#orderQueryEmpty");
    if (empty) {
      empty.innerHTML = `<div class="empty-icon">⚠️</div><h3>订单加载失败</h3><p>${escapeHtml(error.message)}</p>`;
      empty.classList.remove("is-hidden");
    }
    const meta = $("#orderQueryMeta");
    if (meta) meta.textContent = `导出记录 #${exportId} · 加载失败`;
    const pager = $("#orderQueryPager");
    if (pager) pager.innerHTML = "";
  } finally {
    if (Number(state.orderQuery.exportId) === Number(exportId)) {
      state.orderQuery.loading = false;
    }
  }
}

function renderOrderQuery() {
  const query = state.orderQuery;
  const exportId = query.exportId;
  const meta = $("#orderQueryMeta");
  if (meta) {
    meta.textContent = `导出记录 #${exportId ?? "—"} · 处理后 ${query.total} 单`;
  }
  const body = $("#orderQueryTableBody");
  const empty = $("#orderQueryEmpty");
  const pager = $("#orderQueryPager");
  if (!body) return;

  if (!query.items.length) {
    body.innerHTML = "";
    if (empty) {
      empty.innerHTML = `<div class="empty-icon">📦</div><h3>暂无处理后订单</h3><p>当前导出记录没有处理后订单数据。</p>`;
      empty.classList.remove("is-hidden");
    }
    if (pager) pager.innerHTML = "";
    return;
  }
  if (empty) empty.classList.add("is-hidden");

  body.innerHTML = query.items.map((item) => {
    const expanded = query.expanded.has(Number(item.processed_id));
    const giftBadge = item.has_gift
      ? `<span class="badge badge-presale">含 AI 赠品</span>`
      : `<span class="badge badge-muted">否</span>`;
    return `
      <tr class="query-row">
        <td><strong>${escapeHtml(item.order_no || "—")}</strong></td>
        <td class="query-products-cell">${escapeHtml(item.products || "—")}</td>
        <td>${escapeHtml(item.recipient_name || "—")}</td>
        <td>${escapeHtml(item.recipient_phone || "—")}</td>
        <td class="query-address-cell">${escapeHtml(item.recipient_address || "—")}</td>
        <td>${escapeHtml(item.seller_note || "—")}</td>
        <td>${giftBadge}</td>
        <td>
          <button class="btn btn-ghost btn-sm query-expand-btn" type="button"
            data-query-toggle="${escapeHtml(item.processed_id)}">
            ${expanded ? "收起" : "展开"}
          </button>
        </td>
      </tr>
      ${expanded ? renderOrderQueryDetailRow(item) : ""}`;
  }).join("");
  renderOrderQueryPager();
}

function renderOrderQueryDetailRow(item) {
  const lines = Array.isArray(item.product_lines) ? item.product_lines : [];
  let detailHtml;
  if (!lines.length) {
    detailHtml = `<div class="muted small">暂无商品行明细</div>`;
  } else {
    detailHtml = `
      <table class="query-detail-table">
        <thead>
          <tr><th>商品名</th><th>型号</th><th>件数</th><th>是否赠品</th></tr>
        </thead>
        <tbody>
          ${lines.map((line) => {
            const flags = Array.isArray(line?.flags) ? line.flags : [];
            const isGift = Boolean(line?.is_gift)
              || line?.source === "ai_append"
              || flags.includes("AI追加赠品");
            return `
              <tr>
                <td>${escapeHtml(line?.product_name || "—")}</td>
                <td>${line?.product_model ? `<span class="insight-model-badge">${escapeHtml(line.product_model)}</span>` : "—"}</td>
                <td>${escapeHtml(line?.quantity ?? 0)}</td>
                <td>${isGift ? `<span class="badge badge-presale">赠品</span>` : `<span class="badge badge-muted">正常</span>`}</td>
              </tr>`;
          }).join("")}
        </tbody>
      </table>`;
  }
  return `
    <tr class="query-detail-row">
      <td colspan="8">
        <div class="query-detail-box">
          <div class="query-detail-title">商品行明细</div>
          ${detailHtml}
        </div>
      </td>
    </tr>`;
}

function toggleOrderQueryRow(processedId) {
  const query = state.orderQuery;
  if (!processedId) return;
  if (query.expanded.has(processedId)) {
    query.expanded.delete(processedId);
  } else {
    query.expanded.add(processedId);
  }
  renderOrderQuery();
}

function renderOrderQueryPager() {
  const pager = $("#orderQueryPager");
  if (!pager) return;
  const query = state.orderQuery;
  const totalPages = Math.max(1, Math.ceil(query.total / query.size));
  if (query.total <= query.size) {
    pager.innerHTML = query.total
      ? `<span class="muted small">共 ${escapeHtml(query.total)} 单</span>`
      : "";
    return;
  }
  const page = query.page;
  pager.innerHTML = `
    <button class="btn btn-ghost btn-sm" type="button"
      data-query-page="${page - 1}" ${page <= 1 ? "disabled" : ""}>上一页</button>
    <span class="query-page-info">第 ${escapeHtml(page)} / ${escapeHtml(totalPages)} 页 · 共 ${escapeHtml(query.total)} 单</span>
    <button class="btn btn-ghost btn-sm" type="button"
      data-query-page="${page + 1}" ${page >= totalPages ? "disabled" : ""}>下一页</button>`;
}

/* ------------------------------------------------------------------ */
/* AI 智能处理助手（对话 + 预览 + 撤销）                                 */
/* ------------------------------------------------------------------ */
function bindAiAppend() {
  $("#aiPreviewBtn")?.addEventListener("click", previewAiAppend);
  $("#aiConfirmBtn")?.addEventListener("click", confirmAiAppend);
  $("#aiRevokeBtn")?.addEventListener("click", revokeAiAppend);

  // 候选完整商品名一键复制
  $("#aiChat")?.addEventListener("click", async (event) => {
    const copyBtn = event.target.closest("[data-copy-candidate]");
    if (!copyBtn) return;
    const text = copyBtn.dataset.copyCandidate || "";
    try {
      await navigator.clipboard.writeText(text);
      toast(`已复制完整商品名：${text}`, "success", 2600);
    } catch (_) {
      toast("复制失败，请手动选择候选文本复制", "error");
    }
  });

  // 预览后如果又改了输入框，禁止误确认旧预览
  $("#aiInstruction")?.addEventListener("input", () => {
    const preview = state.aiAppend.preview;
    if (!preview) return;
    if ($("#aiInstruction").value.trim() !== preview.instruction) {
      $("#aiConfirmBar").classList.add("is-hidden");
      $("#aiConfirmBtn").disabled = true;
    } else {
      syncAiConfirmBar(preview);
    }
  });

  $("#aiInstruction")?.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
      event.preventDefault();
      if (state.aiAppend.exportId) previewAiAppend();
    }
  });
}

function resetAiAppendPane(exportId) {
  state.aiAppend.exportId = exportId || null;
  state.aiAppend.preview = null;
  state.aiAppend.loading = false;

  const instruction = $("#aiInstruction");
  if (instruction) {
    instruction.value = "";
    instruction.disabled = !exportId;
  }
  const previewBtn = $("#aiPreviewBtn");
  if (previewBtn) {
    previewBtn.disabled = !exportId;
    previewBtn.textContent = "解析并预览";
  }
  const confirmBar = $("#aiConfirmBar");
  if (confirmBar) confirmBar.classList.add("is-hidden");
  const confirmBtn = $("#aiConfirmBtn");
  if (confirmBtn) {
    confirmBtn.disabled = true;
    confirmBtn.textContent = "确认执行（覆盖上一次追加）";
  }
  const revokeBtn = $("#aiRevokeBtn");
  if (revokeBtn) {
    revokeBtn.disabled = !exportId;
    revokeBtn.textContent = "撤销追加";
  }
  const chat = $("#aiChat");
  if (chat) {
    chat.innerHTML = "";
    if (exportId) {
      appendAiMessage(
        "assistant",
        `<p class="ai-msg-text">你好，我是 AI 智能处理助手。请一次性输入<strong>最终完整</strong>的满赠规则，例如：</p>
         <p class="ai-example">买 2 个【商品A】送 1 个【商品B】，仅限一次</p>
         <p class="ai-msg-text">当前导出任务：<strong>#${escapeHtml(exportId)}</strong>。每次执行都会以<strong>原始商品快照</strong>重算，并覆盖上一次追加。</p>`
      );
    }
  }
}

function openAiAppend(exportId) {
  openAssistant("append", Number(exportId));
}

function closeAiAppend() {
  closeAssistant();
}

function scrollAiChat() {
  const chat = $("#aiChat");
  if (!chat) return;
  requestAnimationFrame(() => {
    chat.scrollTop = chat.scrollHeight;
  });
}

function appendAiMessage(role, html, extraClass = "") {
  const chat = $("#aiChat");
  if (!chat) return null;

  const row = document.createElement("div");
  row.className = `ai-msg ai-msg-${role}${extraClass ? ` ${extraClass}` : ""}`;
  const avatar = role === "user" ? "👤" : (role === "system" ? "✨" : "🤖");
  row.innerHTML = `
    <span class="ai-msg-avatar" aria-hidden="true">${avatar}</span>
    <div class="ai-msg-body">${html}</div>
  `;
  chat.appendChild(row);
  scrollAiChat();
  return row;
}

function appendAiText(role, text, extraClass = "") {
  return appendAiMessage(
    role,
    `<p class="ai-msg-text">${escapeHtml(text)}</p>`,
    extraClass
  );
}

function appendThinkingBubble() {
  const row = appendAiMessage(
    "assistant",
    `<div class="ai-thinking">
       <span class="ai-thinking-dot"></span>
       <span class="ai-thinking-dot"></span>
       <span class="ai-thinking-dot"></span>
       <span>AI 正在思考中…</span>
     </div>`,
    "ai-msg-thinking"
  );
  return row;
}

function appendAiBlockBubble(reason, candidates = []) {
  const candidateList = Array.isArray(candidates) ? candidates : [];
  const candidatesHtml = candidateList.length
    ? `<div class="ai-candidate-block">
         <span class="ai-candidate-title">完整商品名候选（点击复制后重新发送）</span>
         <div class="ai-candidate-list">
           ${candidateList.map((name) => `
             <button type="button" class="ai-candidate-chip"
               data-copy-candidate="${escapeHtml(name)}"
               title="点击复制完整商品名">
               <span>${escapeHtml(name)}</span>
               <em>复制</em>
             </button>`).join("")}
         </div>
       </div>`
    : "";
  appendAiMessage(
    "assistant",
    `<div class="ai-block-bubble">
       <strong>⛔ 指令已拦截</strong>
       <p>${escapeHtml(reason)}</p>
       ${candidatesHtml}
     </div>`,
    "ai-msg-block"
  );
}

function setAiComposeLoading(loading) {
  const textarea = $("#aiInstruction");
  const button = $("#aiPreviewBtn");
  const hasTask = Boolean(state.aiAppend.exportId);
  if (textarea) textarea.disabled = loading || !hasTask;
  if (button) {
    button.disabled = loading || !hasTask;
    button.textContent = loading ? "AI 思考中…" : "解析并预览";
  }
}

async function previewAiAppend() {
  const exportId = state.aiAppend.exportId;
  const instruction = $("#aiInstruction").value.trim();
  if (!exportId || state.aiAppend.loading) return;
  if (!instruction) {
    toast("请先输入追加指令", "info", 2600);
    $("#aiInstruction").focus();
    return;
  }

  state.aiAppend.loading = true;
  state.aiAppend.preview = null;
  $("#aiConfirmBar").classList.add("is-hidden");
  appendAiText("user", instruction);
  $("#aiInstruction").value = "";

  const thinking = appendThinkingBubble();
  setAiComposeLoading(true);

  try {
    const result = await api(`/exports/${encodeURIComponent(exportId)}/ai-preview`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ instruction }),
    });

    thinking?.remove();

    if (result.blocked) {
      appendAiBlockBubble(
        result.block_reason || "指令已拦截，请调整后重试",
        result.candidates || []
      );
      return;
    }

    state.aiAppend.preview = result;
    appendAiPreviewBubble(result);
    syncAiConfirmBar(result);
  } catch (error) {
    thinking?.remove();
    appendAiText("assistant", `预览失败：${error.message}`, "ai-msg-error");
    toast(`预览失败：${error.message}`, "error", 6000);
  } finally {
    state.aiAppend.loading = false;
    setAiComposeLoading(false);
  }
}

function appendAiPreviewBubble(preview) {
  const explanation = preview.explanation
    ? `<p class="ai-explanation">${escapeHtml(preview.explanation)}</p>`
    : "";
  appendAiMessage(
    "assistant",
    `${explanation}${renderAiPreview(preview)}`,
    "ai-msg-preview"
  );
}

function renderAiPreview(preview) {
  const items = Array.isArray(preview.items) ? preview.items : [];
  const revoked = Number(preview.revoked_orders || 0);
  const skippedOrders = Array.isArray(preview.skipped_orders)
    ? preview.skipped_orders
    : [];
  const skippedCount = Number(
    preview.skipped_orders_count ?? skippedOrders.length
  ) || 0;

  const summary = `
    <div class="ai-preview-summary">
      <span class="ai-preview-count">匹配 ${escapeHtml(preview.matched_orders || 0)} 单</span>
      <span class="ai-preview-gifts">预计追加 ${escapeHtml(preview.total_gift_items || 0)} 件赠品</span>
      ${skippedCount ? `<span class="ai-preview-skipped">跳过 ${escapeHtml(skippedCount)} 单</span>` : ""}
      ${revoked ? `<span class="ai-preview-revoke">将撤销 ${escapeHtml(revoked)} 单旧追加</span>` : ""}
    </div>`;

  const matchedHtml = items.length
    ? `<div class="ai-section-label">命中订单</div>
       <div class="ai-order-list">${items.map(renderAiOrderCard).join("")}</div>`
    : `<div class="ai-empty-note">
         新指令没有命中订单${skippedCount ? "；部分订单因不满足条件被跳过" : ""}${revoked ? "；确认后将撤销历史追加" : ""}。
       </div>`;

  const skippedHtml = skippedCount
    ? `<div class="ai-skipped-block">
         <div class="ai-skipped-head">
           <strong>跳过订单</strong>
           <span>另有 ${escapeHtml(skippedCount)} 单因不满足条件被跳过</span>
         </div>
         <div class="ai-skipped-orders">
           ${skippedOrders.slice(0, 50).map((order) => (
             `<span class="ai-skipped-order">${escapeHtml(order.order_no || order)}</span>`
           )).join("")}
           ${skippedOrders.length > 50 ? `<span class="ai-skipped-more">等 ${escapeHtml(skippedOrders.length)} 单</span>` : ""}
         </div>
       </div>`
    : "";

  return `
    <div class="ai-preview-card">
      ${summary}
      ${matchedHtml}
      ${skippedHtml}
    </div>`;
}

function renderAiOrderCard(item) {
  const addedBadges = (item.added_items || []).map((entry) => (
    `<span class="ai-gift-badge">+${escapeHtml(entry.quantity)} ${escapeHtml(entry.product_name)}</span>`
  )).join("");

  const rules = (item.matched_rules || []).map((rule) => {
    const mode = rule.is_stackable ? "叠加" : "封顶";
    return `
      <div class="ai-rule-pill">
        <b>买 ${escapeHtml(rule.buy_qty)} 送 ${escapeHtml(rule.gift_qty)}</b>
        <span>「${escapeHtml(rule.target_product)}」→「${escapeHtml(rule.gift_product)}」</span>
        <em>${mode} · 实际 ${escapeHtml(rule.matched_qty)} 件 · 触发 ${escapeHtml(rule.times)} 次 · 共送 ${escapeHtml(rule.gift_total)} 件</em>
      </div>`;
  }).join("");

  return `
    <article class="ai-order-card">
      <div class="ai-order-head">
        <div class="ai-order-no"><span>订单</span><strong>${escapeHtml(item.order_no)}</strong></div>
        <div class="ai-gift-badges">${addedBadges}</div>
      </div>
      <div class="ai-compare-table">
        <div class="ai-compare-row ai-compare-head">
          <div>改前（原始快照）</div>
          <div>改后（新增赠品高亮）</div>
        </div>
        <div class="ai-compare-row">
          <div class="ai-products-before">${renderProductSegments(item.before_products)}</div>
          <div class="ai-products-after">${renderProductSegments(item.after_products, item)}</div>
        </div>
      </div>
      <div class="ai-rule-block">
        <span class="ai-rule-label">命中规则</span>
        <div class="ai-rule-pills">${rules}</div>
      </div>
    </article>`;
}

function splitProductSegments(text) {
  return String(text || "")
    .split(",")
    .map((segment) => segment.trim())
    .filter(Boolean);
}

function productSegmentName(segment) {
  const star = segment.lastIndexOf("*");
  const namePart = star > 0 ? segment.slice(0, star) : segment;
  const paren = namePart.lastIndexOf("(");
  return (paren > 0 ? namePart.slice(0, paren) : namePart).trim();
}

function renderProductSegments(text, item = null) {
  const segments = splitProductSegments(text);
  if (!segments.length) {
    return `<span class="muted">—</span>`;
  }

  const beforeCounts = {};
  if (item) {
    splitProductSegments(item.before_products).forEach((segment) => {
      const name = productSegmentName(segment);
      beforeCounts[name] = (beforeCounts[name] || 0) + 1;
    });
  }
  const addedNames = new Set(
    (item?.added_items || []).map((entry) => entry.product_name)
  );

  return segments.map((segment) => {
    let isGift = false;
    if (item && addedNames.has(productSegmentName(segment))) {
      const name = productSegmentName(segment);
      if (beforeCounts[name] > 0) {
        beforeCounts[name] -= 1;
      } else {
        isGift = true;
      }
    }
    return `<span class="ai-product-seg${isGift ? " is-gift" : ""}">${escapeHtml(segment)}</span>`;
  }).join(`<span class="ai-product-comma">,</span>`);
}

function syncAiConfirmBar(preview) {
  const items = Array.isArray(preview.items) ? preview.items : [];
  const revoked = Number(preview.revoked_orders || 0);
  const hasChanges = items.length > 0 || revoked > 0;
  const bar = $("#aiConfirmBar");

  if (!hasChanges) {
    bar.classList.add("is-hidden");
    $("#aiConfirmBtn").disabled = true;
    return;
  }

  $("#aiConfirmTitle").textContent = `导出记录 #${state.aiAppend.exportId} · 待确认`;
  $("#aiConfirmSummary").textContent =
    `匹配 ${preview.matched_orders || 0} 单 · 追加 ${preview.total_gift_items || 0} 件赠品`
    + (revoked ? ` · 撤销 ${revoked} 单旧追加` : "");
  $("#aiConfirmBtn").textContent = "确认执行（覆盖上一次追加）";
  $("#aiConfirmBtn").disabled = false;
  bar.classList.remove("is-hidden");
}

async function confirmAiAppend() {
  const exportId = state.aiAppend.exportId;
  const preview = state.aiAppend.preview;
  if (!exportId || !preview) {
    toast("请先解析并预览指令", "info", 2600);
    return;
  }

  const button = $("#aiConfirmBtn");
  button.disabled = true;
  button.textContent = "执行中…";

  try {
    const result = await api(`/exports/${encodeURIComponent(exportId)}/ai-confirm`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        instruction: preview.instruction,
        actions: preview.actions,
        conditions: preview.conditions || null,
        expected: (preview.items || []).map((item) => ({
          processed_id: item.processed_id,
          before_products: item.before_products,
          after_products: item.after_products,
        })),
      }),
    });

    const parts = [
      `已更新 ${result.updated_orders || 0} 单，追加 ${result.total_gift_items || 0} 件赠品`,
    ];
    if (result.revoked_orders) {
      parts.push(`撤销旧追加 ${result.revoked_orders} 单`);
    }
    appendAiText("system", `✅ ${parts.join("；")}。再次输入新的完整指令会覆盖本次结果。`);
    toast(parts.join("；"), "success", 6000);

    state.aiAppend.preview = null;
    $("#aiConfirmBar").classList.add("is-hidden");
    $("#aiConfirmBtn").textContent = "确认执行（覆盖上一次追加）";
    $("#aiConfirmBtn").disabled = true;
  } catch (error) {
    appendAiText("assistant", `执行失败：${error.message}`, "ai-msg-error");
    toast(`执行失败：${error.message}`, "error", 7000);
    button.disabled = false;
    button.textContent = "确认执行（覆盖上一次追加）";
  }
}

async function revokeAiAppend() {
  const exportId = state.aiAppend.exportId;
  if (!exportId) return;

  const confirmed = window.confirm(
    "确定撤销该导出记录的全部 AI 追加吗？\n商品将恢复为原始快照，追加记录会清空。"
  );
  if (!confirmed) return;

  const button = $("#aiRevokeBtn");
  const originalText = button.textContent;
  button.disabled = true;
  button.textContent = "撤销中…";

  try {
    const result = await api(`/exports/${encodeURIComponent(exportId)}/ai-revoke`, {
      method: "POST",
    });
    appendAiText(
      "system",
      `✅ ${result.message || `已撤销 ${result.revoked_orders || 0} 单 AI 追加`}。`
    );
    toast(
      result.message || `已撤销 ${result.revoked_orders || 0} 单 AI 追加`,
      result.revoked_orders ? "success" : "info",
      5000
    );
    state.aiAppend.preview = null;
    $("#aiConfirmBar").classList.add("is-hidden");
    $("#aiInstruction").value = "";
  } catch (error) {
    appendAiText("assistant", `撤销失败：${error.message}`, "ai-msg-error");
    toast(`撤销失败：${error.message}`, "error", 7000);
  } finally {
    button.disabled = false;
    button.textContent = originalText;
  }
}

/* ------------------------------------------------------------------ */
/* 商品配置中心                                                        */
/* ------------------------------------------------------------------ */
function bindProductCenter() {
  const openBtn = $("#openProductsBtn");
  const overlay = $("#productsOverlay");
  if (!openBtn || !overlay) return;

  openBtn.addEventListener("click", openProductCenter);
  $("#closeProductsBtn")?.addEventListener("click", closeProductCenter);
  overlay.addEventListener("click", (event) => {
    if (event.target === overlay) closeProductCenter();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !overlay.classList.contains("is-hidden")) {
      closeProductCenter();
    }
  });
  $("#refreshProductsBtn")?.addEventListener("click", () => loadProducts(true));
  $("#productsTableBody")?.addEventListener("change", handleProductConfigChange);
}

function openProductCenter() {
  $("#productsOverlay").classList.remove("is-hidden");
  $("#productsOverlay").setAttribute("aria-hidden", "false");
  document.body.style.overflow = "hidden";
  loadProducts();
}

function closeProductCenter() {
  $("#productsOverlay").classList.add("is-hidden");
  $("#productsOverlay").setAttribute("aria-hidden", "true");
  document.body.style.overflow = "";
}

async function loadProducts(showToast = false) {
  const body = $("#productsTableBody");
  const empty = $("#productsEmpty");
  const count = $("#productsCount");
  body.innerHTML = `<tr><td colspan="6" class="muted">加载中…</td></tr>`;
  empty.classList.add("is-hidden");

  try {
    const data = await api("/products");
    const items = Array.isArray(data) ? data : (data.items || []);
    renderProducts(items);
    if (showToast) toast("商品配置已刷新", "success", 2200);
  } catch (error) {
    body.innerHTML = "";
    empty.classList.remove("is-hidden");
    empty.innerHTML = `
      <div class="empty-icon">⚠️</div>
      <h3>商品列表加载失败</h3>
      <p>${escapeHtml(error.message)}</p>
      <button class="btn btn-ghost" type="button" id="retryProductsBtn">重试</button>
    `;
    $("#retryProductsBtn")?.addEventListener("click", () => loadProducts(true));
    count.textContent = "加载失败";
    toast(`商品列表加载失败：${error.message}`, "error", 5000);
  }
}

function renderProducts(items) {
  const body = $("#productsTableBody");
  const empty = $("#productsEmpty");
  const count = $("#productsCount");
  count.textContent = `共 ${items.length} 个商品`;

  if (!items.length) {
    body.innerHTML = "";
    empty.classList.remove("is-hidden");
    return;
  }
  empty.classList.add("is-hidden");

  body.innerHTML = items.map((item) => {
    const type = item.product_type || "—";
    const typeText = String(type);
    const typeClass = typeText.includes("预售")
      ? "badge-presale"
      : (typeText.includes("现货") ? "badge-stock" : "badge-muted");
    const canShip = item.can_ship !== false;

    return `
      <tr data-id="${escapeHtml(item.id)}"
          data-can-ship="${canShip ? "1" : "0"}"
          data-arrival="${escapeHtml(item.arrival_time || "")}">
        <td><strong>${escapeHtml(item.product_id || "—")}</strong></td>
        <td class="product-title-cell">
          <strong>${escapeHtml(item.product_title || "—")}</strong>
        </td>
        <td>
          <div>${escapeHtml(item.product_model || "—")}</div>
          <div class="product-sub">型号ID：${escapeHtml(item.model_id || "—")}</div>
        </td>
        <td><span class="badge ${typeClass}">${escapeHtml(type)}</span></td>
        <td>
          <label class="switch" title="切换是否可发货">
            <input type="checkbox" class="product-can-ship" ${canShip ? "checked" : ""}>
            <span class="switch-slider"></span>
          </label>
        </td>
        <td>
          <input type="month" class="product-arrival"
                 value="${escapeHtml(item.arrival_time || "")}"
                 aria-label="预计到货时间">
        </td>
      </tr>
    `;
  }).join("");
}

async function handleProductConfigChange(event) {
  const target = event.target;
  if (!target.matches(".product-can-ship, .product-arrival")) return;

  const row = target.closest("tr[data-id]");
  if (!row) return;

  const id = row.dataset.id;
  const switchInput = row.querySelector(".product-can-ship");
  const arrivalInput = row.querySelector(".product-arrival");
  const previous = {
    canShip: row.dataset.canShip === "1",
    arrival: row.dataset.arrival || "",
  };
  const canShip = switchInput.checked;
  const arrival = arrivalInput.value || "";

  row.dataset.canShip = canShip ? "1" : "0";
  row.dataset.arrival = arrival;
  switchInput.disabled = true;
  arrivalInput.disabled = true;
  row.classList.add("is-saving");

  try {
    await api(`/products/${encodeURIComponent(id)}/config`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        can_ship: canShip,
        arrival_time: arrival || null,
      }),
    });
    toast("配置已更新", "success", 2200);
  } catch (error) {
    switchInput.checked = previous.canShip;
    arrivalInput.value = previous.arrival;
    row.dataset.canShip = previous.canShip ? "1" : "0";
    row.dataset.arrival = previous.arrival;

    const message = error.status === 404
      ? "后端尚未提供商品配置接口 PUT /api/products/{id}/config"
      : error.message;
    toast(`配置更新失败：${message}`, "error", 5000);
  } finally {
    switchInput.disabled = false;
    arrivalInput.disabled = false;
    row.classList.remove("is-saving");
  }
}

function init() {
  bindUpload();
  bindProductImport();
  bindProductCenter();
  bindProgress();
  bindSplit();
  bindRecords();
  bindDrawer();
  bindInsightDrawer();
  bindAiAppend();
  bindAssistant();
  bindGlobalNavigation();
  setProgressNavEnabled(false);
  updateStartButton();
  restoreLastTask();

  // 便于直接打开记录页（也方便联调时截图/刷新）
  const requestedView = new URLSearchParams(window.location.search).get("view");
  if (requestedView === "records") {
    showView("records");
    loadRecords();
  }
  if (new URLSearchParams(window.location.search).get("products") === "1") {
    openProductCenter();
  }
}

document.addEventListener("DOMContentLoaded", init);
