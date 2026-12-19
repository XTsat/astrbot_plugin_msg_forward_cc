/* 转发面板：通过 AstrBot bridge 读取后端状态与转发记录，并提交规则 / 队列 / 汇总池操作。
 * 所有网络请求都走 bridge（沙箱 iframe 里裸 fetch / EventSource 必然 401）；
 * 会话块（UMO）的群名 / 昵称来自后端附带的 umo_info（AstrBot 会话别名，与 /data/trace 同源）；
 * 所有服务端字符串都经 escapeHtml 再进 DOM。 */

const BRIDGE_WAIT_ATTEMPTS = 20;
const BRIDGE_WAIT_INTERVAL_MS = 100;
const POLL_INTERVAL_MS = 4000;
const SEARCH_DEBOUNCE_MS = 300;

const STATUS_META = {
  queued: { text: "已入队", cls: "warn" },
  pooled: { text: "已入汇总池", cls: "info" },
  sent: { text: "已发送", cls: "ok" },
  failed: { text: "失败", cls: "bad" },
};

const VIA_TEXT = {
  direct: "直接转发",
  native: "原生转发",
  queue: "发送队列",
  digest: "定时汇总",
};

const TYPE_FALLBACK = {
  GroupMessage: "群聊",
  FriendMessage: "私聊",
  group: "群聊",
  private: "私聊",
  friend: "私聊",
};

const state = {
  bridge: null,
  tab: "records",
  stats: null,
  rules: [],
  queue: null,
  digest: null,
  records: [],
  umoInfo: {},
  contentCatalog: [],
  defaultContentTypes: [],
  graphPositions: {},
  graphView: { scale: 1, tx: 0, ty: 0 },
  graphSelected: null,
  graphGroups: [],
  graphEditMode: "direct",
  graphDrag: null,
  graphPan: null,
  recordStatus: "all",
  recordKeyword: "",
  recordRequest: 0,
  busy: false,
  timer: null,
  searchTimer: null,
  modalResolve: null,
};

const els = {
  panelTitle: document.getElementById("panel-title"),
  statusPill: document.getElementById("status-pill"),
  statusText: document.getElementById("status-text"),
  btnRefresh: document.getElementById("btn-refresh"),
  stats: document.getElementById("stats"),
  tabs: document.getElementById("tabs"),
  tabRecordsCount: document.getElementById("tab-records-count"),
  tabQueueCount: document.getElementById("tab-queue-count"),
  tabDigestCount: document.getElementById("tab-digest-count"),
  panes: Array.from(document.querySelectorAll(".pane")),
  btnGraphReset: document.getElementById("btn-graph-reset"),
  graphCanvas: document.getElementById("graph-canvas"),
  graphEdges: document.getElementById("graph-edges"),
  graphNodes: document.getElementById("graph-nodes"),
  graphViewport: document.getElementById("graph-viewport"),
  graphZoomLabel: document.getElementById("graph-zoom-label"),
  btnGraphResetView: document.getElementById("btn-graph-reset-view"),
  graphLayout: document.getElementById("graph-layout"),
  graphEditor: document.getElementById("graph-editor"),
  graphEditorEmpty: document.getElementById("graph-editor-empty"),
  graphForm: document.getElementById("graph-form"),
  graphRuleId: document.getElementById("graph-rule-id"),
  graphRuleTitle: document.getElementById("graph-rule-title"),
  graphRuleInfo: document.getElementById("graph-rule-info"),
  graphMoveUp: document.getElementById("graph-move-up"),
  graphMoveDown: document.getElementById("graph-move-down"),
  graphDelete: document.getElementById("graph-delete"),
  graphSourceNewRule: document.getElementById("graph-source-new-rule"),
  graphEnabled: document.getElementById("graph-enabled"),
  graphHideHeader: document.getElementById("graph-hide-header"),
  graphRemark: document.getElementById("graph-remark"),
  graphTargets: document.getElementById("graph-targets"),
  graphContentHint: document.getElementById("graph-content-hint"),
  graphContentTypes: document.getElementById("graph-content-types"),
  graphContentInherit: document.getElementById("graph-content-inherit"),
  graphModeChips: document.getElementById("graph-mode-chips"),
  graphQueueField: document.getElementById("graph-queue-field"),
  graphQueueInterval: document.getElementById("graph-queue-interval"),
  graphDigestField: document.getElementById("graph-digest-field"),
  graphDigestMinutes: document.getElementById("graph-digest-minutes"),
  graphDailyField: document.getElementById("graph-daily-field"),
  graphDigestDaily: document.getElementById("graph-digest-daily"),
  graphAlsoField: document.getElementById("graph-also-field"),
  graphDigestAlso: document.getElementById("graph-digest-also"),
  graphDuplicate: document.getElementById("graph-duplicate"),
  graphEditorCancel: document.getElementById("graph-editor-cancel"),
  graphSourcePanel: document.getElementById("graph-source-panel"),
  graphSourceUmos: document.getElementById("graph-source-umos"),
  graphSourceHint: document.getElementById("graph-source-hint"),
  graphSourceRules: document.getElementById("graph-source-rules"),
  recordFilters: document.getElementById("record-filters"),
  recordSearch: document.getElementById("record-search"),
  btnRecordsClear: document.getElementById("btn-records-clear"),
  recordList: document.getElementById("record-list"),
  recordEmpty: document.getElementById("record-empty"),
  btnRuleAdd: document.getElementById("btn-rule-add"),
  ruleForm: document.getElementById("rule-form"),
  btnRuleCancel: document.getElementById("btn-rule-cancel"),
  ruleSources: document.getElementById("rule-sources"),
  ruleTargets: document.getElementById("rule-targets"),
  ruleRemark: document.getElementById("rule-remark"),
  ruleHideHeader: document.getElementById("rule-hide-header"),
  queueStatus: document.getElementById("queue-status"),
  btnQueueToggle: document.getElementById("btn-queue-toggle"),
  btnQueuePause: document.getElementById("btn-queue-pause"),
  btnQueueFlush: document.getElementById("btn-queue-flush"),
  btnQueueClear: document.getElementById("btn-queue-clear"),
  queueEntries: document.getElementById("queue-entries"),
  queueEmpty: document.getElementById("queue-empty"),
  digestStatus: document.getElementById("digest-status"),
  btnDigestToggle: document.getElementById("btn-digest-toggle"),
  btnDigestFlush: document.getElementById("btn-digest-flush"),
  btnDigestClear: document.getElementById("btn-digest-clear"),
  digestPools: document.getElementById("digest-pools"),
  digestEmpty: document.getElementById("digest-empty"),
  toast: document.getElementById("toast"),
  modal: document.getElementById("modal"),
  modalTitle: document.getElementById("modal-title"),
  modalDesc: document.getElementById("modal-desc"),
  modalInput: document.getElementById("modal-input"),
  modalOk: document.getElementById("modal-ok"),
  modalCancel: document.getElementById("modal-cancel"),
};

/* ---- bridge 与请求 ---- */

function currentBridge() {
  return window.AstrBotPluginView ?? window.AstrBotPluginPage ?? null;
}

async function waitForBridge() {
  for (let attempt = 0; attempt < BRIDGE_WAIT_ATTEMPTS; attempt += 1) {
    const sdk = currentBridge();
    if (sdk) return sdk;
    await new Promise((resolve) => setTimeout(resolve, BRIDGE_WAIT_INTERVAL_MS));
  }
  throw new Error("bridge 未就绪：请从 AstrBot 插件详情页打开本视图");
}

function unwrap(result) {
  if (result && typeof result === "object" && "status" in result && "data" in result) {
    return result.data;
  }
  return result;
}

async function apiGet(endpoint, params) {
  if (!state.bridge) throw new Error("bridge 未就绪");
  return unwrap(await state.bridge.apiGet(endpoint, params || {}));
}

async function apiPost(endpoint, body) {
  if (!state.bridge) throw new Error("bridge 未就绪");
  return unwrap(await state.bridge.apiPost(endpoint, body || {}));
}

function errorMessage(error) {
  if (error instanceof Error) return error.message;
  return String(error ?? "未知错误");
}

function t(key, fallback) {
  try {
    const value = state.bridge && typeof state.bridge.t === "function"
      ? state.bridge.t(key, fallback)
      : fallback;
    return value || fallback;
  } catch {
    return fallback;
  }
}

async function performAction(action, payload) {
  if (state.busy) return;
  state.busy = true;
  try {
    const result = await apiPost("panel/action", { action, ...(payload || {}) });
    toast((result && result.message) || "操作已完成");
    await refreshAll();
  } catch (error) {
    toast(`操作失败：${errorMessage(error)}`, true);
  } finally {
    state.busy = false;
  }
}

/* ---- 小工具 ---- */

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[ch]));
}

function toast(message, isError) {
  if (!message) return;
  const node = document.createElement("div");
  node.textContent = message;
  if (isError) node.className = "err";
  els.toast.appendChild(node);
  setTimeout(() => node.remove(), isError ? 5200 : 3200);
}

function pad(value) {
  return String(value).padStart(2, "0");
}

function formatTs(ts) {
  const value = Number(ts) || 0;
  if (value <= 0) return "—";
  const date = new Date(value * 1000);
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

function formatCountdown(dueAt) {
  const due = Number(dueAt) || 0;
  if (due <= 0) return "未排期";
  const wait = due - Date.now() / 1000;
  if (wait <= 0) return "即将发送";
  if (wait < 60) return `${Math.ceil(wait)} 秒后`;
  return `${Math.ceil(wait / 60)} 分钟后`;
}

function formatSeconds(seconds) {
  const value = Number(seconds) || 0;
  return value > 0 ? `${value}s` : "关闭";
}

function formatMinutes(minutes) {
  const value = Number(minutes) || 0;
  return value > 0 ? `${value} 分钟` : "关闭";
}

function badge(text, cls) {
  return `<span class="badge ${cls || ""}">${escapeHtml(text)}</span>`;
}

/* ---- UMO 会话块 ---- */

function parseUmoLocal(umo) {
  const raw = String(umo || "");
  const parts = raw.split(":");
  const messageType = parts.length >= 2 ? parts[1] : "";
  return {
    umo: raw,
    platform: parts[0] || "unknown",
    platform_label: parts[0] || "unknown",
    message_type: messageType || "unknown",
    message_type_label: TYPE_FALLBACK[messageType] || messageType || "未知",
    session_id: parts.length >= 3 ? parts.slice(2).join(":") : raw,
    display_name: "",
    auto_name: "",
    user_alias: "",
  };
}

function umoInfoOf(umo) {
  return (state.umoInfo && state.umoInfo[umo]) || parseUmoLocal(umo);
}

function umoChip(umo) {
  const raw = String(umo || "").trim();
  if (!raw) return `<span class="umo-unknown">—</span>`;
  const info = umoInfoOf(raw);
  const name = String(info.user_alias || info.auto_name || info.display_name || "").trim();
  const sid = String(info.session_id || raw).trim();
  const label = name || sid;
  const idPart = name && name !== sid ? `<span class="umo-id">${escapeHtml(sid)}</span>` : "";
  const typeLabel = info.message_type_label || TYPE_FALLBACK[info.message_type] || info.message_type || "未知";
  const isPrivate = /私聊|private|friend/i.test(`${info.message_type || ""} ${typeLabel}`);
  const title = name ? `${raw}\n群名 / 昵称：${name}` : raw;
  const platformLabel = info.platform_label || info.platform || "unknown";
  return (
    `<span class="umo${isPrivate ? " umo-private" : ""}" title="${escapeHtml(title)}">` +
    `<span class="umo-platform">${escapeHtml(platformLabel)}</span>` +
    `<span class="umo-type">${escapeHtml(typeLabel)}</span>` +
    `<span class="umo-name">${escapeHtml(label)}</span>` +
    `${idPart}</span>`
  );
}

function umoStack(umos) {
  const list = (Array.isArray(umos) ? umos : umos ? [umos] : [])
    .map((umo) => String(umo || "").trim())
    .filter(Boolean);
  if (list.length === 0) return `<span class="umo-unknown">—</span>`;
  return `<span class="umo-stack">${list.map(umoChip).join("")}</span>`;
}

/* ---- 自定义确认 / 输入弹窗 ---- */

function openModal({ title, desc, value = "", withInput = false, confirmText = "确定" }) {
  return new Promise((resolve) => {
    state.modalResolve = resolve;
    els.modalTitle.textContent = title;
    els.modalDesc.textContent = desc || "";
    els.modalInput.hidden = !withInput;
    els.modalInput.value = value;
    els.modalOk.textContent = confirmText;
    els.modal.hidden = false;
    if (withInput) {
      setTimeout(() => {
        els.modalInput.focus();
        els.modalInput.select();
      }, 30);
    } else {
      els.modalOk.focus();
    }
  });
}

function closeModal(result) {
  els.modal.hidden = true;
  const resolve = state.modalResolve;
  state.modalResolve = null;
  if (resolve) resolve(result);
}

async function confirmAction(title, desc, confirmText = "确定") {
  const result = await openModal({ title, desc, confirmText });
  return result === true;
}

async function promptText(title, desc, value = "", confirmText = "保存") {
  const result = await openModal({ title, desc, value, withInput: true, confirmText });
  return typeof result === "string" ? result : null;
}

/* ---- 状态加载 ---- */

function setStatus(kind, text) {
  els.statusPill.classList.toggle("is-ok", kind === "ok");
  els.statusPill.classList.toggle("is-warn", kind === "warn");
  els.statusPill.classList.toggle("is-bad", kind === "bad");
  els.statusText.textContent = text;
}

function updateStatusPill() {
  if (state.queue && state.queue.paused) setStatus("warn", "队列已暂停");
  else setStatus("ok", "运行中");
}

async function loadState(options = {}) {
  try {
    const data = await apiGet("panel/state");
    state.stats = data.stats || null;
    state.rules = Array.isArray(data.rules) ? data.rules : [];
    state.queue = data.queue || null;
    state.digest = data.digest || null;
    state.contentCatalog = Array.isArray(data.content_types) ? data.content_types : [];
    state.defaultContentTypes = Array.isArray(data.default_content_types_keys)
      ? data.default_content_types_keys
      : [];
    state.umoInfo = { ...state.umoInfo, ...(data.umo_info || {}) };
    updateStatusPill();
    renderState();
  } catch (error) {
    setStatus("bad", "连接失败");
    if (!options.silent) toast(`加载面板状态失败：${errorMessage(error)}`, true);
  }
}

async function loadRecords(options = {}) {
  const requestSeq = ++state.recordRequest;
  try {
    const params = { limit: 200 };
    if (state.recordStatus !== "all") params.status = state.recordStatus;
    if (state.recordKeyword) params.keyword = state.recordKeyword;
    const data = await apiGet("panel/records", params);
    if (requestSeq !== state.recordRequest) return; // 丢弃过期响应（连续输入搜索时）
    state.records = Array.isArray(data.records) ? data.records : [];
    state.umoInfo = { ...state.umoInfo, ...(data.umo_info || {}) };
    renderRecords();
  } catch (error) {
    if (!options.silent) toast(`加载转发记录失败：${errorMessage(error)}`, true);
  }
}

async function refreshAll(options = {}) {
  await loadState(options);
  if (state.tab === "records") await loadRecords(options);
}

function startPolling() {
  stopPolling();
  state.timer = setInterval(() => {
    if (document.hidden || state.busy || state.graphDrag || state.graphPan) return;
    loadState({ silent: true });
    if (state.tab === "records") loadRecords({ silent: true });
  }, POLL_INTERVAL_MS);
}

function stopPolling() {
  if (state.timer) {
    clearInterval(state.timer);
    state.timer = null;
  }
}

/* ---- 渲染：概览与标签计数 ---- */

function statCard(card) {
  return `
    <div class="stat ${card.tone || ""}">
      <div class="stat-label">${escapeHtml(card.label)}</div>
      <div class="stat-value">${escapeHtml(card.value)}</div>
      <div class="stat-sub">${escapeHtml(card.sub || "")}</div>
    </div>`;
}

function setCount(element, value) {
  if (!element) return;
  element.textContent = value > 0 ? String(value) : "";
}

function renderStats() {
  const stats = state.stats;
  if (!stats) {
    els.stats.innerHTML = "";
    return;
  }
  const cards = [
    {
      label: "转发规则",
      value: `${stats.rules_enabled}/${stats.rules_total}`,
      sub: `启用 ${stats.rules_enabled} 条 · 共 ${stats.rules_total} 条`,
      tone: "info",
    },
    {
      label: "发送队列积压",
      value: String(stats.queue_pending ?? 0),
      sub: stats.queue_paused ? "队列已暂停" : "按间隔逐条发送",
      tone: stats.queue_paused ? "warn" : "",
    },
    {
      label: "定时汇总待发",
      value: String(stats.digest_pending ?? 0),
      sub: "各汇总池合计",
      tone: stats.digest_pending > 0 ? "info" : "",
    },
    {
      label: "本次运行已发送",
      value: String(stats.sent ?? 0),
      sub: "直接 / 原生 / 队列 / 汇总",
      tone: "ok",
    },
    {
      label: "本次运行失败",
      value: String(stats.failed ?? 0),
      sub: stats.failed > 0 ? "点「失败」筛选查看" : "暂无失败",
      tone: stats.failed > 0 ? "bad" : "",
    },
  ];
  els.stats.innerHTML = cards.map(statCard).join("");
  setCount(els.tabQueueCount, stats.queue_pending);
  setCount(els.tabDigestCount, stats.digest_pending);
}

/* ---- 渲染：转发记录 ---- */

function statusBadge(status) {
  const meta = STATUS_META[status] || { text: status || "未知", cls: "" };
  return badge(meta.text, meta.cls);
}

function renderRecords() {
  const rows = state.records;
  els.recordEmpty.hidden = rows.length > 0;
  els.recordList.hidden = rows.length === 0;
  setCount(els.tabRecordsCount, rows.length);
  if (rows.length === 0) {
    els.recordList.innerHTML = "";
    return;
  }
  els.recordList.innerHTML = rows.map(recordRow).join("");
}

function recordRow(rec) {
  const status = String(rec.status || "");
  const ruleParts = [];
  if (rec.rule_label) ruleParts.push(`<span class="rule-id">${escapeHtml(rec.rule_label)}</span>`);
  if (rec.rule_name) ruleParts.push(`<span>${escapeHtml(rec.rule_name)}</span>`);
  const ruleHtml = ruleParts.length ? `<span class="record-rule">${ruleParts.join("")}</span>` : "";
  const detail = rec.detail
    ? `<span class="record-detail">${escapeHtml(rec.detail)}</span>`
    : "";
  const viaText = VIA_TEXT[rec.via] || rec.via || "—";
  const summary = rec.summary || "（无摘要）";
  return `
    <li class="record ${escapeHtml(status)}">
      <div class="record-head">
        <span class="record-time">${escapeHtml(formatTs(rec.ts))}</span>
        ${statusBadge(status)}
        <span class="tag">${escapeHtml(viaText)}</span>
        ${ruleHtml}
      </div>
      <div class="record-route">
        ${umoStack([rec.source])}
        <span class="route-arrow" aria-hidden="true">→</span>
        ${umoStack([rec.target])}
      </div>
      <div class="record-summary">${escapeHtml(summary)}${detail}</div>
    </li>`;
}

/* ---- 渲染：规则 ---- */

function ruleTagList(rule) {
  const tags = [];
  tags.push(rule.enabled ? badge("已启用", "ok") : badge("已停用", "bad"));
  if (rule.hide_header) tags.push(badge("隐藏来源头", "info"));
  if (rule.content_types_custom) {
    tags.push(badge(`内容类型：${(rule.content_types || []).join("/") || "无"}`, "info"));
  }
  if (rule.at_lookup) tags.push(badge("@ 昵称反查", "info"));
  if (rule.cooldown > 0) tags.push(badge(`冷却 ${rule.cooldown}s`));
  if (rule.queue_interval > 0) tags.push(badge(`队列间隔 ${rule.queue_interval}s`, "warn"));
  if (rule.queue_max > 0) tags.push(badge(`队列上限 ${rule.queue_max} 条`));
  if (rule.queue_backlog > 0) tags.push(badge(`当前积压 ${rule.queue_backlog} 条`, "warn"));
  if (rule.digest_minutes > 0) tags.push(badge(`汇总每 ${rule.digest_minutes} 分钟`, "info"));
  if (rule.digest_daily_at) tags.push(badge(`每天 ${rule.digest_daily_at} 汇总`, "info"));
  if (rule.digest_minutes > 0 || rule.digest_daily_at) {
    if (rule.digest_also_send) tags.push(badge("同时照常转发"));
    if (rule.digest_has_types) {
      tags.push(badge(`进池类型：${(rule.digest_content_types || []).join("/") || "无"}`));
    }
    if (rule.digest_preserve_forward) tags.push(badge("聊天记录单独发"));
  }
  const senderMode = rule.sender_filter_mode || "inherit";
  const senderCount = (rule.sender_filter_list || []).length;
  if (senderMode !== "inherit" || senderCount > 0) {
    const modeText = {
      off: "不过滤",
      blacklist: "黑名单",
      whitelist: "白名单",
      inherit: "继承全局",
    }[senderMode] || senderMode;
    tags.push(badge(`用户名单：${modeText}${senderCount ? `（${senderCount} 人）` : ""}`));
  }
  if (rule.use_proxy) tags.push(badge("媒体用代理"));
  return tags.join("");
}

/* ---- 渲染：发送队列 ---- */

function groupQueueEntries(entries) {
  const groups = new Map();
  for (const entry of entries) {
    const key = entry.rule_key || "unknown";
    let group = groups.get(key);
    if (!group) {
      group = { key, rule_label: entry.rule_label || "", rule_name: entry.rule_name || "", items: [] };
      groups.set(key, group);
    }
    group.items.push(entry);
  }
  return Array.from(groups.values());
}

function queueItemRow(entry) {
  const tags = [];
  if (entry.interval > 0) tags.push(badge(`间隔 ${entry.interval}s`, "warn"));
  if (entry.due_in > 0) tags.push(badge(`约 ${entry.due_in} 秒后`, "info"));
  if (entry.native) tags.push(badge("待原生转发", "info"));
  return `
    <li class="item sub-item queue-item" data-drag-id="${escapeHtml(entry.uid || "")}">
      <span class="drag-handle" draggable="true" title="拖动调整发送顺序" aria-label="拖动调整发送顺序">⋮⋮</span>
      <div class="sub-item-main">
        <div class="sub-item-head">
          ${umoStack([entry.target])}
          <span class="spacer"></span>
          ${tags.join("")}
        </div>
        <div class="item-meta">${escapeHtml(entry.summary || "（无摘要）")}</div>
      </div>
      <button class="small ghost danger" type="button" data-act="queue-item-delete" data-uid="${escapeHtml(entry.uid || "")}">删除</button>
    </li>`;
}

function renderQueue() {
  const queue = state.queue;
  if (!queue) return;
  const cards = [
    {
      label: "队列总开关",
      value: queue.enabled ? "已启用" : "已停用",
      sub: queue.enabled ? "按间隔逐条发送" : "所有规则立即转发",
      tone: queue.enabled ? "ok" : "warn",
    },
    {
      label: "消费状态",
      value: queue.paused ? "已暂停" : "运行中",
      sub: queue.paused ? "积压暂不发送" : "worker 正常消费",
      tone: queue.paused ? "warn" : "ok",
    },
    { label: "默认间隔", value: formatSeconds(queue.default_interval), sub: "规则未单独设置时继承" },
    {
      label: "队列总上限",
      value: queue.max_size > 0 ? `${queue.max_size} 条` : "无限制",
      sub: "全部规则合计",
    },
    {
      label: "当前积压",
      value: `${queue.pending} 条`,
      sub: `媒体缓存保留 ${queue.retention_hours} 小时`,
      tone: queue.pending > 0 ? "warn" : "",
    },
    { label: "媒体本地化", value: queue.localize_label || queue.localize_mode || "—", sub: "入队前处理策略" },
    { label: "发送节奏", value: queue.pacing_label || queue.pacing_mode || "—", sub: "计时对象为批" },
    {
      label: "多目标同批",
      value: queue.batch_label || (queue.batch_targets ? "开启" : "关闭"),
      sub: "同一消息的多个目标一起发",
    },
  ];
  els.queueStatus.innerHTML = cards.map(statCard).join("");
  els.btnQueueToggle.textContent = queue.enabled ? "停用队列" : "启用队列";
  els.btnQueuePause.textContent = queue.paused ? "恢复队列" : "暂停队列";
  els.btnQueuePause.disabled = !queue.enabled && queue.pending === 0 && !queue.paused;
  els.btnQueueFlush.disabled = queue.pending === 0;
  els.btnQueueClear.disabled = queue.pending === 0;

  const entries = queue.entries || [];
  els.queueEmpty.hidden = entries.length > 0;
  els.queueEntries.hidden = entries.length === 0;
  if (entries.length === 0) {
    els.queueEntries.innerHTML = "";
    return;
  }
  const groups = groupQueueEntries(entries);
  els.queueEntries.innerHTML = groups.map((group) => `
    <li class="queue-group" data-rule-key="${escapeHtml(group.key)}">
      <div class="group-head">
        <span class="rule-id">${escapeHtml(group.rule_label || "?")}</span>
        <span class="item-title">${escapeHtml(group.rule_name || "未命名规则")}</span>
        <span class="hint">${group.items.length} 条待发 · 拖动 ⋮⋮ 调整发送顺序</span>
      </div>
      <ul class="item-list drag-list">
        ${group.items.map(queueItemRow).join("")}
      </ul>
    </li>`).join("");
}

/* ---- 渲染：定时汇总 ---- */

function poolItemRow(pool, item) {
  const sender = item.sender_name ? ` · ${item.sender_name}` : "";
  return `
    <li class="item sub-item pool-item" data-drag-id="${escapeHtml(item.uid || "")}">
      <span class="drag-handle" draggable="true" title="拖动调整汇总顺序" aria-label="拖动调整汇总顺序">⋮⋮</span>
      <div class="sub-item-main">
        <div class="sub-item-head">
          ${umoStack([item.source_umo])}
          <span class="spacer"></span>
          <span class="record-time">${escapeHtml(formatTs(item.ts))}${escapeHtml(sender)}</span>
        </div>
        <div class="item-meta">${escapeHtml(item.summary || "（无摘要）")}</div>
      </div>
      <button class="small ghost danger" type="button" data-act="digest-item-delete" data-pool="${escapeHtml(pool.key)}" data-uid="${escapeHtml(item.uid || "")}">删除</button>
    </li>`;
}

function renderDigest() {
  const digest = state.digest;
  if (!digest) return;
  const cards = [
    {
      label: "汇总总开关",
      value: digest.enabled ? "已启用" : "已停用",
      sub: digest.enabled ? "周期内消息先攒着" : "所有规则按普通流程转发",
      tone: digest.enabled ? "ok" : "warn",
    },
    { label: "默认周期", value: formatMinutes(digest.default_minutes), sub: "规则未单独设置时继承" },
    { label: "合并门槛", value: `${digest.min_count} 条`, sub: "少于门槛也按汇总记录发出" },
    {
      label: "汇总提示",
      value: digest.summary_label || digest.summary_mode || "—",
      sub: "记录内第一条 / 单独一条 / 不显示",
    },
    {
      label: "待发消息",
      value: `${digest.pending} 条`,
      sub: `${(digest.pools || []).length} 个汇总池`,
      tone: digest.pending > 0 ? "warn" : "",
    },
  ];
  els.digestStatus.innerHTML = cards.map(statCard).join("");
  els.btnDigestToggle.textContent = digest.enabled ? "停用汇总" : "启用汇总";
  els.btnDigestFlush.disabled = digest.pending === 0;
  els.btnDigestClear.disabled = digest.pending === 0;

  const pools = digest.pools || [];
  els.digestEmpty.hidden = pools.length > 0;
  els.digestPools.hidden = pools.length === 0;
  if (pools.length === 0) {
    els.digestPools.innerHTML = "";
    return;
  }
  els.digestPools.innerHTML = pools.map((pool) => {
    const title = pool.rule_name || "未命名规则";
    const schedule = pool.daily_at ? `每天 ${pool.daily_at}` : `每 ${pool.interval_minutes} 分钟`;
    const items = pool.items || [];
    const tags = [
      badge(schedule),
      badge(formatCountdown(pool.due_at), "warn"),
      badge(`攒 ${pool.count} 条`, "info"),
    ];
    if (pool.also_send) tags.push(badge("同时照常转发"));
    if (pool.preserve_forward) tags.push(badge("聊天记录单独发"));
    const itemsHtml = items.length
      ? `<ul class="item-list drag-list" data-pool-key="${escapeHtml(pool.key)}">
           ${items.map((item) => poolItemRow(pool, item)).join("")}
         </ul>
         <span class="hint">拖动 ⋮⋮ 调整发送顺序；到点按这里从上到下合并发出</span>`
      : "";
    return `
      <li class="item digest-pool">
        <div class="item-head">
          <span class="rule-id">${escapeHtml(pool.rule_label || "?")}</span>
          <span class="item-title">${escapeHtml(title)}</span>
          <div class="item-actions">
            <button class="small" type="button" data-act="digest-flush-pool" data-pool="${escapeHtml(pool.key)}">立即发送</button>
          </div>
        </div>
        <div class="route-grid">
          <div class="route-side">
            <span class="route-side-label">来源</span>
            ${umoStack(pool.sources || [])}
          </div>
          <span class="route-arrow" aria-hidden="true">→</span>
          <div class="route-side">
            <span class="route-side-label">目标</span>
            ${umoStack([pool.target])}
          </div>
        </div>
        <div class="tag-row">${tags.join("")}</div>
        ${itemsHtml}
      </li>`;
  }).join("");
}

/* ---- 渲染：节点图 ---- */

const GRAPH_SOURCE_X = 40;
const GRAPH_RULE_X = 480;
const GRAPH_TOP = 40;
const GRAPH_RULE_GAP = 200;
const GRAPH_GROUP_GAP = 64;
const GRAPH_MIN_SCALE = 0.35;
const GRAPH_MAX_SCALE = 2.4;
const GRAPH_WHEEL_ZOOM_SPEED = 0.0015;

function graphGroupKey(rule) {
  const sources = (rule.sources || []).map((umo) => String(umo || "").trim()).filter(Boolean);
  return sources.slice().sort().join("\n") || "__none__";
}

function buildGraphGroups() {
  const map = new Map();
  for (const rule of state.rules) {
    const key = graphGroupKey(rule);
    let group = map.get(key);
    if (!group) {
      group = { key, id: "", sources: rule.sources || [], rules: [] };
      map.set(key, group);
    }
    group.rules.push(rule);
  }
  const groups = Array.from(map.values());
  groups.forEach((group, index) => {
    group.id = `g${index}`;
  });
  state.graphGroups = groups;
  if (state.graphSelected) {
    if (state.graphSelected.type === "rule") {
      if (!state.rules.some((rule) => rule.id === state.graphSelected.id)) {
        state.graphSelected = null;
      }
    } else if (state.graphSelected.type === "source") {
      if (!groups.some((group) => group.key === state.graphSelected.key)) {
        state.graphSelected = null;
      }
    }
  }
  return groups;
}

function computeGraphDefaultPositions(groups) {
  const positions = {};
  let y = GRAPH_TOP;
  for (const group of groups) {
    const blockHeight = Math.max(group.rules.length * GRAPH_RULE_GAP, 150);
    // 来源节点在整组出口节点之间垂直居中，读起来不偏向第一行
    positions[`group:${group.key}`] = {
      x: GRAPH_SOURCE_X,
      y: y + Math.max(0, (blockHeight - 90) / 2),
    };
    group.rules.forEach((rule, index) => {
      positions[`rule:${rule.id}`] = { x: GRAPH_RULE_X, y: y + index * GRAPH_RULE_GAP };
    });
    y += blockHeight + GRAPH_GROUP_GAP;
  }
  return positions;
}

function ensureGraphPositions(groups) {
  const defaults = computeGraphDefaultPositions(groups);
  const merged = {};
  for (const [key, pos] of Object.entries(defaults)) {
    merged[key] = state.graphPositions[key] || pos;
  }
  state.graphPositions = merged;
  return merged;
}

function graphSourceNode(group, pos) {
  const selected = Boolean(
    state.graphSelected
    && state.graphSelected.type === "source"
    && state.graphSelected.key === group.key
  );
  const ids = group.rules.map((rule) => `#${rule.id}`).join(" · ");
  return `
    <div class="gnode gnode-source${selected ? " is-selected" : ""}" data-node-type="source" data-group-id="${group.id}" style="left:${pos.x}px;top:${pos.y}px">
      <div class="gnode-head">
        <span class="gnode-tag">来源</span>
        <span class="gnode-count">${group.rules.length} 条出口规则</span>
      </div>
      <div class="gnode-body">${umoStack(group.sources)}</div>
      <div class="gnode-foot">${escapeHtml(ids)}</div>
    </div>`;
}

function graphRuleNode(rule, pos, group) {
  const selected = Boolean(
    state.graphSelected
    && state.graphSelected.type === "rule"
    && state.graphSelected.id === rule.id
  );
  const mode = rule.forward_mode || "direct";
  let modeLabel = "立即转发";
  let modeTone = "ok";
  if (mode === "queue") {
    modeLabel = `发送队列 ${rule.queue_interval}s`;
    modeTone = "warn";
  } else if (mode === "digest") {
    const parts = [];
    if (rule.digest_daily_at) parts.push(`每天 ${rule.digest_daily_at}`);
    if (rule.digest_minutes > 0) parts.push(`${rule.digest_minutes} 分钟`);
    modeLabel = `定时汇总${parts.length ? ` ${parts.join(" / ")}` : ""}`;
    modeTone = "info";
  }
  const ctLabel = rule.content_types_custom
    ? `类型 ${(rule.content_types || []).join("/") || "无"}`
    : "";
  const title = rule.remark || `规则 #${rule.id}`;
  return `
    <div class="gnode gnode-rule mode-${escapeHtml(mode)}${rule.enabled ? "" : " is-disabled"}${selected ? " is-selected" : ""}" data-node-type="rule" data-rule-id="${rule.id}" data-group-id="${group.id}" style="left:${pos.x}px;top:${pos.y}px">
      <div class="gnode-head">
        <span class="rule-id">#${rule.id}</span>
        <span class="gnode-title">${escapeHtml(title)}</span>
        ${badge(rule.enabled ? "启用" : "停用", rule.enabled ? "ok" : "bad")}
      </div>
      <div class="gnode-body">
        <span class="route-side-label">出口</span>
        ${umoStack(rule.targets)}
      </div>
      <div class="tag-row">
        ${badge(modeLabel, modeTone)}
        ${rule.hide_header ? badge("隐藏来源头", "info") : ""}
        ${ctLabel ? badge(ctLabel, "info") : ""}
      </div>
    </div>`;
}

function drawGraphEdges() {
  const groups = state.graphGroups || [];
  const nodes = els.graphNodes;
  if (!nodes) return;
  const ruleNodes = new Map(
    Array.from(nodes.querySelectorAll(".gnode-rule")).map((el) => [Number(el.dataset.ruleId), el])
  );
  const groupNodes = new Map(
    Array.from(nodes.querySelectorAll(".gnode-source")).map((el) => [el.dataset.groupId, el])
  );
  const paths = [];
  for (const group of groups) {
    const sourceEl = groupNodes.get(group.id);
    if (!sourceEl) continue;
    const sx = sourceEl.offsetLeft + sourceEl.offsetWidth;
    const sy = sourceEl.offsetTop + sourceEl.offsetHeight / 2;
    for (const rule of group.rules) {
      const ruleEl = ruleNodes.get(rule.id);
      if (!ruleEl) continue;
      const rx = ruleEl.offsetLeft;
      const ry = ruleEl.offsetTop + ruleEl.offsetHeight / 2;
      const dx = Math.max(36, Math.abs(rx - sx) / 2);
      const d = `M ${sx} ${sy} C ${sx + dx} ${sy}, ${rx - dx} ${ry}, ${rx} ${ry}`;
      const mode = rule.forward_mode || "direct";
      const cls = ["graph-edge", `mode-${mode}`, rule.enabled ? "" : "is-disabled"]
        .filter(Boolean)
        .join(" ");
      paths.push(`<path class="${cls}" d="${d}" />`);
    }
  }
  els.graphEdges.innerHTML = paths.join("");
}

function renderGraph() {
  const groups = buildGraphGroups();
  if (groups.length === 0) {
    els.graphNodes.innerHTML =
      `<div class="empty graph-empty"><b>暂无转发规则</b><span>先到「规则」页新建规则，节点图会自动生成</span></div>`;
    els.graphEdges.innerHTML = "";
    els.graphViewport.style.width = "0px";
    els.graphViewport.style.height = "0px";
    state.graphView = { scale: 1, tx: 0, ty: 0 };
    applyGraphView();
    return;
  }
  ensureGraphPositions(groups);
  const parts = [];
  for (const group of groups) {
    const gpos = state.graphPositions[`group:${group.key}`] || { x: GRAPH_SOURCE_X, y: GRAPH_TOP };
    parts.push(graphSourceNode(group, gpos));
    for (const rule of group.rules) {
      const rpos = state.graphPositions[`rule:${rule.id}`] || { x: GRAPH_RULE_X, y: gpos.y };
      parts.push(graphRuleNode(rule, rpos, group));
    }
  }
  els.graphNodes.innerHTML = parts.join("");
  let maxRight = 0;
  let maxBottom = 0;
  for (const el of els.graphNodes.querySelectorAll(".gnode")) {
    maxRight = Math.max(maxRight, el.offsetLeft + el.offsetWidth);
    maxBottom = Math.max(maxBottom, el.offsetTop + el.offsetHeight);
  }
  const width = Math.max(maxRight + 64, 560);
  const height = Math.max(maxBottom + 64, 520);
  els.graphNodes.style.width = `${width}px`;
  els.graphNodes.style.height = `${height}px`;
  els.graphViewport.style.width = `${width}px`;
  els.graphViewport.style.height = `${height}px`;
  els.graphEdges.style.width = `${width}px`;
  els.graphEdges.style.height = `${height}px`;
  els.graphEdges.setAttribute("viewBox", `0 0 ${width} ${height}`);
  drawGraphEdges();
  applyGraphView();
  if (state.graphSelected && !els.graphEditor.hidden) {
    positionGraphEditor(selectedGraphNode());
  }
}

function applyGraphView() {
  const view = state.graphView;
  if (els.graphViewport) {
    els.graphViewport.style.transform =
      `translate(${view.tx}px, ${view.ty}px) scale(${view.scale})`;
  }
  if (els.graphCanvas) {
    els.graphCanvas.style.backgroundSize =
      `${22 * view.scale}px ${22 * view.scale}px`;
    els.graphCanvas.style.backgroundPosition = `${view.tx}px ${view.ty}px`;
  }
  if (els.graphZoomLabel) {
    els.graphZoomLabel.textContent = `${Math.round(view.scale * 100)}%`;
  }
  if (state.graphSelected && els.graphEditor && !els.graphEditor.hidden) {
    positionGraphEditor(selectedGraphNode());
  }
}

function updateGraphSelectionClasses() {
  const selected = state.graphSelected;
  for (const node of els.graphNodes.querySelectorAll(".gnode")) {
    let isSelected = false;
    if (selected && selected.type === "rule") {
      isSelected = node.dataset.nodeType === "rule" && Number(node.dataset.ruleId) === selected.id;
    } else if (selected && selected.type === "source") {
      if (node.dataset.nodeType === "source") {
        const group = state.graphGroups.find((item) => item.id === node.dataset.groupId);
        isSelected = Boolean(group && group.key === selected.key);
      }
    }
    node.classList.toggle("is-selected", isSelected);
  }
}

function selectGraphNode(node) {
  if (!node) return;
  if (node.dataset.nodeType === "rule") {
    state.graphSelected = { type: "rule", id: Number(node.dataset.ruleId) };
  } else {
    const group = state.graphGroups.find((item) => item.id === node.dataset.groupId);
    state.graphSelected = group ? { type: "source", key: group.key } : null;
  }
  updateGraphSelectionClasses();
  renderGraphEditor();
}

function setGraphEditMode(mode) {
  state.graphEditMode = mode;
  for (const chip of els.graphModeChips.querySelectorAll(".chip[data-mode]")) {
    chip.classList.toggle("on", chip.dataset.mode === mode);
  }
  els.graphQueueField.hidden = mode !== "queue";
  els.graphDigestField.hidden = mode !== "digest";
  els.graphDailyField.hidden = mode !== "digest";
  els.graphAlsoField.hidden = mode !== "digest";
}

function selectedGraphNode() {
  if (!state.graphSelected) return null;
  if (state.graphSelected.type === "rule") {
    return els.graphNodes.querySelector(`.gnode-rule[data-rule-id="${state.graphSelected.id}"]`);
  }
  const group = state.graphGroups.find((item) => item.key === state.graphSelected.key);
  if (!group) return null;
  return els.graphNodes.querySelector(`.gnode-source[data-group-id="${group.id}"]`);
}

async function moveSelectedRule(delta) {
  if (!state.graphSelected || state.graphSelected.type !== "rule") return;
  const ids = state.rules.map((rule) => rule.id);
  const index = ids.indexOf(state.graphSelected.id);
  const target = index + delta;
  if (index < 0 || target < 0 || target >= ids.length) {
    toast(delta < 0 ? "已经是第一条规则" : "已经是最后一条规则", true);
    return;
  }
  [ids[index], ids[target]] = [ids[target], ids[index]];
  await performAction("rule_reorder", { order: ids });
  state.graphSelected = { type: "rule", id: target + 1 };
  updateGraphSelectionClasses();
  renderGraphEditor();
}

function positionGraphEditor(node) {
  const popup = els.graphEditor;
  if (!popup || popup.hidden) return;
  const target = node || selectedGraphNode();
  if (!target) return;
  const canvas = els.graphCanvas;
  const view = state.graphView;
  const scale = view.scale || 1;
  // 节点在画布视口里的屏幕坐标（节点坐标在白板内容坐标系里，要经 translate/scale 换算）
  const nodeLeft = view.tx + target.offsetLeft * scale;
  const nodeTop = view.ty + target.offsetTop * scale;
  const nodeWidth = target.offsetWidth * scale;
  const maxW = canvas.clientWidth || 0;
  const maxH = canvas.clientHeight || 0;
  popup.style.visibility = "hidden";
  const w = popup.offsetWidth || 360;
  const h = popup.offsetHeight || 320;
  let left = nodeLeft + nodeWidth + 18;
  if (left + w + 12 > maxW) left = nodeLeft - w - 18;
  if (left + w + 12 > maxW) left = maxW - w - 12;
  if (left < 12) left = 12;
  let top = nodeTop;
  if (top + h + 12 > maxH) top = maxH - h - 12;
  if (top < 12) top = 12;
  popup.style.left = `${left}px`;
  popup.style.top = `${top}px`;
  popup.style.maxHeight = `${Math.max(240, maxH - top - 12)}px`;
  popup.style.visibility = "";
}

function renderGraphEditor() {
  const selected = state.graphSelected;
  if (els.graphEditor) els.graphEditor.hidden = !selected;
  if (!selected) {
    els.graphEditorEmpty.hidden = false;
    els.graphForm.hidden = true;
    els.graphSourcePanel.hidden = true;
    return;
  }
  if (selected.type === "source") {
    const group = state.graphGroups.find((item) => item.key === selected.key);
    if (!group) {
      state.graphSelected = null;
      renderGraphEditor();
      return;
    }
    els.graphEditorEmpty.hidden = true;
    els.graphForm.hidden = true;
    els.graphSourcePanel.hidden = false;
    els.graphSourceUmos.innerHTML = umoStack(group.sources);
    els.graphSourceHint.textContent = `${group.rules.length} 条出口规则从这里出发；点击可选中规则`;
    els.graphSourceRules.innerHTML = group.rules.map((rule) => `
      <li>
        <button type="button" class="small" data-select-rule="${rule.id}">
          <span class="rule-id">#${rule.id}</span>
          <span>${escapeHtml(rule.remark || rule.name || "规则")}</span>
        </button>
      </li>`).join("");
    positionGraphEditor(selectedGraphNode());
    return;
  }
  const rule = state.rules.find((item) => item.id === selected.id);
  if (!rule) {
    state.graphSelected = null;
    renderGraphEditor();
    return;
  }
  els.graphEditorEmpty.hidden = true;
  els.graphSourcePanel.hidden = true;
  els.graphForm.hidden = false;
  els.graphRuleId.textContent = `#${rule.id}`;
  els.graphRuleTitle.textContent = rule.remark || rule.name || "规则";
  if (els.graphRuleInfo) els.graphRuleInfo.innerHTML = ruleTagList(rule);
  const ruleIndex = state.rules.findIndex((item) => item.id === rule.id);
  els.graphMoveUp.disabled = ruleIndex <= 0;
  els.graphMoveDown.disabled = ruleIndex < 0 || ruleIndex >= state.rules.length - 1;
  els.graphEnabled.checked = Boolean(rule.enabled);
  els.graphHideHeader.checked = Boolean(rule.hide_header);
  els.graphRemark.value = rule.remark || "";
  els.graphTargets.value = (rule.targets || []).join("\n");
  const inherited = !rule.content_types_custom;
  els.graphContentInherit.checked = inherited;
  els.graphContentTypes.classList.toggle("is-disabled", inherited);
  const chosen = new Set(rule.content_types_keys || []);
  els.graphContentTypes.innerHTML = (state.contentCatalog || []).map((ct) => `
    <button type="button" class="chip${chosen.has(ct.key) ? " on" : ""}" data-ct="${escapeHtml(ct.key)}">
      ${escapeHtml(ct.label)}
    </button>`).join("");
  const defaultLabels = (state.contentCatalog || [])
    .filter((ct) => (state.defaultContentTypes || []).includes(ct.key))
    .map((ct) => ct.label);
  els.graphContentHint.textContent = `全局默认：${defaultLabels.join(" / ") || "—"}`;
  els.graphQueueInterval.value = String(rule.queue_interval > 0 ? rule.queue_interval : 60);
  els.graphDigestMinutes.value = String(rule.digest_minutes > 0 ? rule.digest_minutes : 60);
  els.graphDigestDaily.value = rule.digest_daily_at || "";
  els.graphDigestAlso.checked = Boolean(rule.digest_also_send);
  setGraphEditMode(rule.forward_mode || "direct");
  positionGraphEditor(selectedGraphNode());
}

function findGraphSourceUnderPoint(clientX, clientY, ownGroupId) {
  for (const node of els.graphNodes.querySelectorAll(".gnode-source")) {
    if (node.dataset.groupId === ownGroupId) continue;
    const rect = node.getBoundingClientRect();
    if (clientX >= rect.left && clientX <= rect.right && clientY >= rect.top && clientY <= rect.bottom) {
      return state.graphGroups.find((group) => group.id === node.dataset.groupId) || null;
    }
  }
  return null;
}

function highlightGraphDropTarget(group) {
  for (const node of els.graphNodes.querySelectorAll(".gnode-source")) {
    node.classList.toggle("is-drop-target", Boolean(group && node.dataset.groupId === group.id));
  }
}

function beginGraphDrag(event, node) {
  if (event.button !== undefined && event.button !== 0) return;
  const positionKey = node.dataset.nodeType === "source"
    ? (() => {
      const group = state.graphGroups.find((item) => item.id === node.dataset.groupId);
      return group ? `group:${group.key}` : "";
    })()
    : `rule:${node.dataset.ruleId}`;
  if (!positionKey) return;
  event.preventDefault();
  const origin = state.graphPositions[positionKey] || { x: node.offsetLeft, y: node.offsetTop };
  const drag = {
    node,
    positionKey,
    startX: event.clientX,
    startY: event.clientY,
    originX: origin.x,
    originY: origin.y,
    moved: false,
    dropGroup: null,
  };
  state.graphDrag = drag;
  node.classList.add("is-dragging");
  try { node.setPointerCapture(event.pointerId); } catch { /* 忽略 */ }

  const onMove = (moveEvent) => {
    if (state.graphDrag !== drag) return;
    const rawDx = moveEvent.clientX - drag.startX;
    const rawDy = moveEvent.clientY - drag.startY;
    if (!drag.moved && Math.abs(rawDx) + Math.abs(rawDy) < 4) return;
    drag.moved = true;
    const scale = state.graphView.scale || 1;
    const dx = rawDx / scale;
    const dy = rawDy / scale;
    const x = Math.max(8, drag.originX + dx);
    const y = Math.max(8, drag.originY + dy);
    node.style.left = `${x}px`;
    node.style.top = `${y}px`;
    state.graphPositions[drag.positionKey] = { x, y };
    drawGraphEdges();
    if (state.graphSelected && els.graphEditor && !els.graphEditor.hidden) {
      positionGraphEditor(selectedGraphNode());
    }
    if (node.dataset.nodeType === "rule") {
      drag.dropGroup = findGraphSourceUnderPoint(moveEvent.clientX, moveEvent.clientY, node.dataset.groupId);
      highlightGraphDropTarget(drag.dropGroup);
    }
  };

  const onUp = async (upEvent) => {
    window.removeEventListener("pointermove", onMove);
    window.removeEventListener("pointerup", onUp);
    window.removeEventListener("pointercancel", onUp);
    state.graphDrag = null;
    node.classList.remove("is-dragging");
    highlightGraphDropTarget(null);
    try { node.releasePointerCapture(upEvent.pointerId); } catch { /* 忽略 */ }
    if (!drag.moved) {
      selectGraphNode(node);
      return;
    }
    if (node.dataset.nodeType === "rule" && drag.dropGroup) {
      const group = drag.dropGroup;
      const ruleId = Number(node.dataset.ruleId);
      const ok = await confirmAction(
        "修改这条规则的来源？",
        `把规则 #${ruleId} 的来源改为这个来源节点的会话？汇总池会按新来源校对。`,
        "修改来源",
      );
      if (ok) {
        await performAction("rule_set_source", { id: ruleId, sources: group.sources });
        return;
      }
      state.graphPositions[drag.positionKey] = { x: drag.originX, y: drag.originY };
    }
    renderGraph();
  };

  window.addEventListener("pointermove", onMove);
  window.addEventListener("pointerup", onUp);
  window.addEventListener("pointercancel", onUp);
}

function handleGraphClickEditor(event) {
  const selectBtn = event.target.closest("button[data-select-rule]");
  if (!selectBtn) return;
  const id = Number(selectBtn.dataset.selectRule);
  const node = els.graphNodes.querySelector(`.gnode-rule[data-rule-id="${id}"]`);
  if (node) {
    selectGraphNode(node);
    node.scrollIntoView({ block: "nearest", inline: "nearest" });
  }
}

function renderState() {
  const hadSelection = Boolean(state.graphSelected);
  renderStats();
  renderQueue();
  renderDigest();
  renderGraph();
  if (hadSelection && !state.graphSelected) renderGraphEditor();
  if (state.tab === "records") renderRecords();
}

/* ---- 标签页与事件 ---- */

function switchTab(tab) {
  state.tab = tab;
  document.body.dataset.tab = tab;
  for (const button of els.tabs.querySelectorAll("button[data-tab]")) {
    button.classList.toggle("on", button.dataset.tab === tab);
  }
  for (const pane of els.panes) {
    pane.hidden = pane.dataset.tab !== tab;
  }
  if (tab === "records") loadRecords();
  if (tab === "graph") {
    renderGraph();
    renderGraphEditor();
  }
}

async function handleDigestClick(event) {
  const flush = event.target.closest("button[data-act='digest-flush-pool']");
  if (flush) {
    await performAction("digest_flush_pool", { key: flush.dataset.pool });
    return;
  }
  const del = event.target.closest("button[data-act='digest-item-delete']");
  if (!del) return;
  const ok = await confirmAction(
    "删除这条待汇总消息？",
    "将从汇总池移除该消息，不再随本批汇总发出（不能撤销）。",
    "删除",
  );
  if (!ok) return;
  await performAction("digest_item_delete", { pool: del.dataset.pool, uid: del.dataset.uid });
}

async function handleQueueClick(event) {
  const del = event.target.closest("button[data-act='queue-item-delete']");
  if (!del) return;
  const uid = del.dataset.uid;
  if (!uid) return;
  const ok = await confirmAction(
    "删除这条待发消息？",
    "将从发送队列移除该消息并清理它的队列媒体缓存（不会影响其它消息）。",
    "删除",
  );
  if (!ok) return;
  await performAction("queue_item_delete", { uid });
}

/* ---- 拖动排序（HTML5 drag）；handle 是唯一的拖动起点，避免和按钮点击打架 ---- */

function setupDragSort(container, options) {
  const { item, group, onReorder, onCancel } = options;
  let dragging = null;
  let draggingGroup = null;
  let dropped = false;

  container.addEventListener("dragstart", (event) => {
    const handle = event.target.closest ? event.target.closest(".drag-handle") : null;
    if (!handle) return;
    const itemEl = handle.closest(item);
    if (!itemEl) return;
    dragging = itemEl;
    draggingGroup = group ? itemEl.closest(group) : container;
    dropped = false;
    itemEl.classList.add("is-dragging");
    if (event.dataTransfer) {
      event.dataTransfer.effectAllowed = "move";
      try {
        event.dataTransfer.setData("text/plain", itemEl.dataset.dragId || "");
      } catch {
        /* 某些环境不允许写 dataTransfer，不影响拖动本身 */
      }
    }
  });

  container.addEventListener("dragover", (event) => {
    if (!dragging) return;
    const scope = draggingGroup || container;
    const target = event.target.closest ? event.target.closest(item) : null;
    if (!target || target === dragging || !scope.contains(target)) return;
    if (group && target.closest(group) !== scope) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
    const rect = target.getBoundingClientRect();
    if (event.clientY > rect.top + rect.height / 2) target.after(dragging);
    else target.before(dragging);
  });

  container.addEventListener("drop", (event) => {
    if (!dragging) return;
    event.preventDefault();
    dropped = true;
    const scope = draggingGroup || container;
    const order = Array.from(scope.querySelectorAll(item))
      .map((el) => el.dataset.dragId)
      .filter(Boolean);
    const dragged = dragging;
    const groupEl = draggingGroup;
    dragging.classList.remove("is-dragging");
    dragging = null;
    draggingGroup = null;
    if (order.length && typeof onReorder === "function") onReorder(order, groupEl);
    void dragged;
  });

  container.addEventListener("dragend", () => {
    if (!dragging) return;
    dragging.classList.remove("is-dragging");
    dragging = null;
    draggingGroup = null;
    if (!dropped && typeof onCancel === "function") onCancel();
  });
}

function bindEvents() {
  els.tabs.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-tab]");
    if (button) switchTab(button.dataset.tab);
  });

  els.recordFilters.addEventListener("click", (event) => {
    const chip = event.target.closest(".chip[data-status]");
    if (!chip) return;
    state.recordStatus = chip.dataset.status;
    for (const item of els.recordFilters.querySelectorAll(".chip")) {
      item.classList.toggle("on", item === chip);
    }
    loadRecords();
  });

  els.recordSearch.addEventListener("input", () => {
    if (state.searchTimer) clearTimeout(state.searchTimer);
    state.searchTimer = setTimeout(() => {
      state.recordKeyword = els.recordSearch.value.trim();
      loadRecords();
    }, SEARCH_DEBOUNCE_MS);
  });

  els.btnRecordsClear.addEventListener("click", async () => {
    const ok = await confirmAction("清空转发记录？", "只会清空本次运行的记录列表，不影响队列与汇总池。", "清空");
    if (!ok) return;
    await performAction("records_clear");
    await loadRecords();
  });

  els.btnRefresh.addEventListener("click", () => refreshAll());

  els.btnRuleAdd.addEventListener("click", () => {
    els.ruleForm.hidden = !els.ruleForm.hidden;
    if (!els.ruleForm.hidden) els.ruleSources.focus();
  });
  els.btnRuleCancel.addEventListener("click", () => {
    els.ruleForm.hidden = true;
  });
  els.ruleForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const sources = els.ruleSources.value.trim();
    const targets = els.ruleTargets.value.trim();
    if (!sources || !targets) {
      toast("请填写来源会话与目标会话（每行一条 UMO）", true);
      return;
    }
    const before = new Set(state.rules.map((rule) => rule.id));
    await performAction("rule_add", {
      sources,
      targets,
      remark: els.ruleRemark.value.trim(),
      hide_header: els.ruleHideHeader.checked,
    });
    els.ruleForm.reset();
    els.ruleForm.hidden = true;
    const created = state.rules.find((rule) => !before.has(rule.id));
    if (created) {
      state.graphSelected = { type: "rule", id: created.id };
      renderGraph();
      updateGraphSelectionClasses();
      renderGraphEditor();
    }
  });

  els.queueEntries.addEventListener("click", handleQueueClick);

  els.graphNodes.addEventListener("pointerdown", (event) => {
    const node = event.target.closest ? event.target.closest(".gnode") : null;
    if (node) beginGraphDrag(event, node);
  });
  els.graphCanvas.addEventListener("pointerdown", (event) => {
    if (event.button !== undefined && event.button !== 0) return;
    const inside = event.target.closest
      ? event.target.closest(".gnode, .graph-editor")
      : null;
    if (inside) return;
    event.preventDefault();
    const pan = {
      startX: event.clientX,
      startY: event.clientY,
      originTx: state.graphView.tx,
      originTy: state.graphView.ty,
      moved: false,
      pointerId: event.pointerId,
    };
    state.graphPan = pan;
    els.graphCanvas.classList.add("is-panning");
    try { els.graphCanvas.setPointerCapture(event.pointerId); } catch { /* 忽略 */ }
    const onMove = (moveEvent) => {
      if (state.graphPan !== pan) return;
      const dx = moveEvent.clientX - pan.startX;
      const dy = moveEvent.clientY - pan.startY;
      if (!pan.moved && Math.abs(dx) + Math.abs(dy) < 4) return;
      pan.moved = true;
      state.graphView.tx = pan.originTx + dx;
      state.graphView.ty = pan.originTy + dy;
      applyGraphView();
    };
    const onUp = (upEvent) => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
      try { els.graphCanvas.releasePointerCapture(upEvent.pointerId); } catch { /* 忽略 */ }
      els.graphCanvas.classList.remove("is-panning");
      const moved = pan.moved;
      state.graphPan = null;
      if (!moved && state.graphSelected) {
        state.graphSelected = null;
        updateGraphSelectionClasses();
        renderGraphEditor();
      }
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
  });
  els.graphCanvas.addEventListener("wheel", (event) => {
    if (event.target.closest && event.target.closest(".graph-editor")) return;
    event.preventDefault();
    const view = state.graphView;
    const rect = els.graphCanvas.getBoundingClientRect();
    const mx = event.clientX - rect.left;
    const my = event.clientY - rect.top;
    const nextScale = Math.max(
      GRAPH_MIN_SCALE,
      Math.min(GRAPH_MAX_SCALE, view.scale * Math.exp(-event.deltaY * GRAPH_WHEEL_ZOOM_SPEED)),
    );
    if (Math.abs(nextScale - view.scale) < 0.0001) return;
    const contentX = (mx - view.tx) / view.scale;
    const contentY = (my - view.ty) / view.scale;
    view.scale = nextScale;
    view.tx = mx - contentX * nextScale;
    view.ty = my - contentY * nextScale;
    applyGraphView();
  }, { passive: false });
  els.btnGraphReset.addEventListener("click", () => {
    state.graphPositions = {};
    renderGraph();
  });
  els.btnGraphResetView.addEventListener("click", () => {
    state.graphView = { scale: 1, tx: 0, ty: 0 };
    applyGraphView();
  });
  els.graphForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!state.graphSelected || state.graphSelected.type !== "rule") return;
    const id = state.graphSelected.id;
    const inherit = els.graphContentInherit.checked;
    const keys = Array.from(els.graphContentTypes.querySelectorAll(".chip.on"))
      .map((chip) => chip.dataset.ct)
      .filter(Boolean);
    if (!inherit && keys.length === 0) {
      toast("至少选择一种内容类型，或勾选继承全局默认内容类型", true);
      return;
    }
    const mode = state.graphEditMode || "direct";
    const payload = {
      id,
      enabled: els.graphEnabled.checked,
      hide_header: els.graphHideHeader.checked,
      remark: els.graphRemark.value.trim(),
      targets: els.graphTargets.value.trim(),
      content_types: inherit ? "inherit" : keys,
      mode,
    };
    if (mode === "queue") {
      payload.queue_interval_seconds = Number(els.graphQueueInterval.value) || 0;
    } else if (mode === "digest") {
      payload.digest_interval_minutes = Number(els.graphDigestMinutes.value) || 0;
      payload.digest_daily_at = els.graphDigestDaily.value.trim();
      payload.digest_also_send = els.graphDigestAlso.checked;
    }
    await performAction("rule_quick_update", payload);
  });
  els.graphModeChips.addEventListener("click", (event) => {
    const chip = event.target.closest(".chip[data-mode]");
    if (!chip) return;
    setGraphEditMode(chip.dataset.mode);
  });
  els.graphContentTypes.addEventListener("click", (event) => {
    const chip = event.target.closest(".chip[data-ct]");
    if (!chip) return;
    if (els.graphContentInherit.checked) return;
    chip.classList.toggle("on");
  });
  els.graphContentInherit.addEventListener("change", () => {
    els.graphContentTypes.classList.toggle("is-disabled", els.graphContentInherit.checked);
  });
  els.graphDuplicate.addEventListener("click", async () => {
    if (!state.graphSelected || state.graphSelected.type !== "rule") return;
    const id = state.graphSelected.id;
    const before = new Set(state.rules.map((rule) => rule.id));
    await performAction("rule_duplicate", { id });
    const created = state.rules.find((rule) => !before.has(rule.id));
    if (created) {
      state.graphSelected = { type: "rule", id: created.id };
      updateGraphSelectionClasses();
      renderGraphEditor();
    }
  });
  els.graphEditorCancel.addEventListener("click", () => {
    state.graphSelected = null;
    updateGraphSelectionClasses();
    renderGraphEditor();
  });
  els.graphMoveUp.addEventListener("click", () => moveSelectedRule(-1));
  els.graphMoveDown.addEventListener("click", () => moveSelectedRule(1));
  els.graphDelete.addEventListener("click", async () => {
    if (!state.graphSelected || state.graphSelected.type !== "rule") return;
    const rule = state.rules.find((item) => item.id === state.graphSelected.id);
    if (!rule) return;
    const ok = await confirmAction(
      `删除规则 #${rule.id}？`,
      `将删除「${rule.name}」，并丢弃它攒下的待汇总消息（不能撤销）。`,
      "删除",
    );
    if (!ok) return;
    await performAction("rule_delete", { id: rule.id });
    state.graphSelected = null;
    updateGraphSelectionClasses();
    renderGraphEditor();
  });
  els.graphSourceNewRule.addEventListener("click", () => {
    const selected = state.graphSelected;
    if (!selected || selected.type !== "source") return;
    const group = state.graphGroups.find((item) => item.key === selected.key);
    if (!group) return;
    els.ruleSources.value = (group.sources || []).join("\n");
    els.ruleTargets.value = "";
    els.ruleRemark.value = "";
    els.ruleHideHeader.checked = true;
    els.ruleForm.hidden = false;
    state.graphSelected = null;
    updateGraphSelectionClasses();
    renderGraphEditor();
    els.ruleTargets.focus();
    els.ruleForm.scrollIntoView({ block: "nearest" });
  });
  els.graphSourceRules.addEventListener("click", handleGraphClickEditor);

  setupDragSort(els.queueEntries, {
    item: "li.queue-item",
    group: ".queue-group",
    onReorder: (order, groupEl) => {
      const ruleKey = groupEl && groupEl.dataset ? groupEl.dataset.ruleKey : "";
      if (!ruleKey) return;
      performAction("queue_item_reorder", { rule_key: ruleKey, order });
    },
    onCancel: renderQueue,
  });
  setupDragSort(els.digestPools, {
    item: "li.pool-item",
    group: ".drag-list",
    onReorder: (order, groupEl) => {
      const poolKey = groupEl && groupEl.dataset ? groupEl.dataset.poolKey : "";
      if (!poolKey) return;
      performAction("digest_item_reorder", { pool: poolKey, order });
    },
    onCancel: renderDigest,
  });

  els.btnQueueToggle.addEventListener("click", () => {
    performAction("queue_toggle", { enabled: !(state.queue && state.queue.enabled) });
  });
  els.btnQueuePause.addEventListener("click", () => {
    const paused = Boolean(state.queue && state.queue.paused);
    performAction(paused ? "queue_resume" : "queue_pause");
  });
  els.btnQueueFlush.addEventListener("click", async () => {
    const pending = state.queue ? state.queue.pending : 0;
    const ok = await confirmAction(
      "立即排空发送队列？",
      `将绕过队列间隔，把当前积压的 ${pending} 条消息一次发出。`,
      "立即排空",
    );
    if (!ok) return;
    await performAction("queue_flush");
  });
  els.btnQueueClear.addEventListener("click", async () => {
    const pending = state.queue ? state.queue.pending : 0;
    const ok = await confirmAction(
      "清空发送队列？",
      `将丢弃当前积压的 ${pending} 条消息并清理它们的媒体缓存（不影响定时汇总池）。`,
      "清空",
    );
    if (!ok) return;
    await performAction("queue_clear");
  });

  els.btnDigestToggle.addEventListener("click", () => {
    performAction("digest_toggle", { enabled: !(state.digest && state.digest.enabled) });
  });
  els.btnDigestFlush.addEventListener("click", async () => {
    const pending = state.digest ? state.digest.pending : 0;
    const ok = await confirmAction(
      "立即发送全部汇总池？",
      `将把各汇总池攒下的 ${pending} 条消息立刻发出，不等周期到点。`,
      "立即发送",
    );
    if (!ok) return;
    await performAction("digest_flush");
  });
  els.btnDigestClear.addEventListener("click", async () => {
    const pending = state.digest ? state.digest.pending : 0;
    const ok = await confirmAction(
      "清空汇总池？",
      `将丢弃攒下还没发的 ${pending} 条消息（不能撤销）。`,
      "清空",
    );
    if (!ok) return;
    await performAction("digest_clear");
  });
  els.digestPools.addEventListener("click", handleDigestClick);

  els.modalOk.addEventListener("click", () => {
    const value = els.modalInput.hidden ? true : els.modalInput.value;
    closeModal(value);
  });
  els.modalCancel.addEventListener("click", () => closeModal(null));
  els.modalInput.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    closeModal(els.modalInput.value);
  });
  els.modal.addEventListener("click", (event) => {
    if (event.target === els.modal) closeModal(null);
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    if (!els.modal.hidden) {
      closeModal(null);
      return;
    }
    if (state.graphSelected) {
      state.graphSelected = null;
      updateGraphSelectionClasses();
      renderGraphEditor();
    }
  });

  window.addEventListener("beforeunload", () => {
    stopPolling();
    if (state.searchTimer) clearTimeout(state.searchTimer);
  });
}

/* ---- 启动 ---- */

function applyContext(context) {
  if (context && typeof context.isDark === "boolean") {
    document.documentElement.dataset.theme = context.isDark ? "dark" : "light";
  }
  const title = t("views.forward_panel.title", "转发面板");
  if (els.panelTitle) els.panelTitle.textContent = title;
  document.title = title;
}

async function main() {
  const bridge = await waitForBridge();
  state.bridge = bridge;
  try {
    await bridge.ready();
  } catch {
    /* 忽略：主题与语言仍有兜底 */
  }
  try {
    if (typeof bridge.getContext === "function") applyContext(bridge.getContext());
  } catch {
    /* 取不到上下文就沿用 HTML 默认标题与样式 */
  }
  if (typeof bridge.onContext === "function") {
    const unsubscribe = bridge.onContext(applyContext);
    window.addEventListener("beforeunload", () => {
      if (typeof unsubscribe === "function") unsubscribe();
    });
  }
  bindEvents();
  await refreshAll();
  startPolling();
}

main().catch((error) => {
  setStatus("bad", "无法连接");
  els.recordEmpty.hidden = false;
  els.recordEmpty.innerHTML =
    `<div class="empty-icon" aria-hidden="true">⚠</div>` +
    `<b>无法加载页面</b>` +
    `<span>${escapeHtml(errorMessage(error))}</span>`;
});
