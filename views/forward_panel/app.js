/* 转发面板：通过 AstrBot bridge 读取后端状态与转发记录，并提交规则 / 队列 / 汇总池操作。
 * 所有网络请求都走 bridge（沙箱 iframe 里裸 fetch / EventSource 必然 401）；
 * 会话块（UMO）的群名 / 昵称来自后端附带的 umo_info（AstrBot 会话别名，与 /data/trace 同源）；
 * 所有服务端字符串都经 escapeHtml 再进 DOM。 */

const BRIDGE_WAIT_ATTEMPTS = 20;
const BRIDGE_WAIT_INTERVAL_MS = 100;
const POLL_INTERVAL_MS = 4000;
const SEARCH_DEBOUNCE_MS = 300;
const TEXT_COLLAPSE_CHARS = 160;
const TEXT_COLLAPSE_LINES = 4;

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

const DELETE_ICON_SVG = `<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h16M9 7V5h6v2M6 7l1 12h10l1-12M10 11v5M14 11v5"/></svg>`;
const SEND_ICON_SVG = `<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 12 20 4l-6 16-3.5-6.5L4 12Z"/></svg>`;
const TEXT_TOGGLE_CHEVRON = `<svg class="text-toggle-chevron" viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>`;

const state = {
  bridge: null,
  tab: "graph",
  panelMode: "simple",
  stats: null,
  rules: [],
  queue: null,
  digest: null,
  records: [],
  umoInfo: {},
  contentCatalog: [],
  defaultContentTypes: [],
  defaultCooldown: 0,
  defaultHideHeader: false,
  settingsData: null,
  settingsActiveGroup: 0,
  settingsDirty: false,
  settingsSpyFrame: null,
  settingsSpyLocked: false,
  settingsSpyTimer: null,
  queueAdvancedOpen: false,
  digestAdvancedOpen: false,
  chatSide: "left",
  chatSideLoaded: false,
  queueActiveKey: null,
  digestActiveKey: null,
  umoPickerTarget: "",
  umoPickerUmos: [],
  umoPickerSelected: new Set(),
  graphPositions: {},
  graphDragged: new Set(),
  graphView: { scale: 1, tx: 0, ty: 0 },
  graphContentWidth: 0,
  graphContentHeight: 0,
  graphViewTouched: false,
  graphFitPending: false,
  graphSelected: null,
  graphGroups: [],
  graphEditMode: "direct",
  graphDrag: null,
  graphPan: null,
  dragActive: false,
  mediaObservers: new Map(),
  recordSignature: "",
  recordActiveKey: null,
  recordMergePools: false,
  recordMergePoolsLoaded: false,
  mediaCache: new Map(),
  recordStatus: "all",
  recordKeyword: "",
  recordRequest: 0,
  expandedText: new Set(),
  busy: false,
  timer: null,
  searchTimer: null,
  modalResolve: null,
};

const els = {
  panelTitle: document.getElementById("panel-title"),
  statusPill: document.getElementById("status-pill"),
  statusText: document.getElementById("status-text"),
  digestStatusPill: document.getElementById("digest-status-pill"),
  digestStatusText: document.getElementById("digest-status-text"),
  btnRefresh: document.getElementById("btn-refresh"),
  panelModeSwitch: document.getElementById("panel-mode-switch"),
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
  graphLayout: document.getElementById("graph-layout"),
  graphEditor: document.getElementById("graph-editor"),
  graphEditorEmpty: document.getElementById("graph-editor-empty"),
  graphForm: document.getElementById("graph-form"),
  graphRuleId: document.getElementById("graph-rule-id"),
  graphRuleTitle: document.getElementById("graph-rule-title"),
  graphRuleInfo: document.getElementById("graph-rule-info"),
  graphDelete: document.getElementById("graph-delete"),
  graphSourceNewRule: document.getElementById("graph-source-new-rule"),
  graphEnabled: document.getElementById("graph-enabled"),
  graphHideHeader: document.getElementById("graph-hide-header"),
  graphSources: document.getElementById("graph-sources"),
  graphTargets: document.getElementById("graph-targets"),
  graphContentTypes: document.getElementById("graph-content-types"),
  graphContentInherit: document.getElementById("graph-content-inherit"),
  graphModeChips: document.getElementById("graph-mode-chips"),
  graphQueueField: document.getElementById("graph-queue-field"),
  graphCooldownField: document.getElementById("graph-cooldown-field"),
  graphCooldown: document.getElementById("graph-cooldown"),
  graphCooldownHint: document.getElementById("graph-cooldown-hint"),
  graphFilterMode: document.getElementById("graph-filter-mode"),
  graphFilterPatternsField: document.getElementById("graph-filter-patterns-field"),
  graphFilterPatterns: document.getElementById("graph-filter-patterns"),
  graphSenderFilterMode: document.getElementById("graph-sender-filter-mode"),
  graphSenderFilterListField: document.getElementById("graph-sender-filter-list-field"),
  graphSenderFilterList: document.getElementById("graph-sender-filter-list"),
  graphQueueMaxField: document.getElementById("graph-queue-max-field"),
  graphQueueMax: document.getElementById("graph-queue-max"),
  graphDownloadMedia: document.getElementById("graph-download-media"),
  graphAtLookup: document.getElementById("graph-at-lookup"),
  graphUseProxy: document.getElementById("graph-use-proxy"),
  graphProxyField: document.getElementById("graph-proxy-field"),
  graphProxyUrl: document.getElementById("graph-proxy-url"),
  graphDigestPreserveField: document.getElementById("graph-digest-preserve-field"),
  graphDigestPreserve: document.getElementById("graph-digest-preserve"),
  graphDigestContentField: document.getElementById("graph-digest-content-field"),
  graphDigestContentTypes: document.getElementById("graph-digest-content-types"),
  graphDigestUnpooledField: document.getElementById("graph-digest-unpooled-field"),
  graphDigestUnpooled: document.getElementById("graph-digest-unpooled"),
  graphQueueInterval: document.getElementById("graph-queue-interval"),
  graphDigestField: document.getElementById("graph-digest-field"),
  graphDigestMinutes: document.getElementById("graph-digest-minutes"),
  graphDailyField: document.getElementById("graph-daily-field"),
  graphDigestDaily: document.getElementById("graph-digest-daily"),
  graphAlsoField: document.getElementById("graph-also-field"),
  graphDigestAlso: document.getElementById("graph-digest-also"),
  graphDuplicate: document.getElementById("graph-duplicate"),
  graphSourcePanel: document.getElementById("graph-source-panel"),
  graphSourceUmos: document.getElementById("graph-source-umos"),
  graphSourceHint: document.getElementById("graph-source-hint"),
  graphSourceRules: document.getElementById("graph-source-rules"),
  recordFilters: document.getElementById("record-filters"),
  recordSearch: document.getElementById("record-search"),
  btnRecordsClear: document.getElementById("btn-records-clear"),
  recordList: document.getElementById("record-list"),
  recordEmpty: document.getElementById("record-empty"),
  recordDetail: document.getElementById("record-detail"),
  recordTotalCount: document.getElementById("record-total-count"),
  recordMergePools: document.getElementById("record-merge-pools"),
  btnRuleAdd: document.getElementById("btn-rule-add"),
  ruleForm: document.getElementById("rule-form"),
  btnRuleCancel: document.getElementById("btn-rule-cancel"),
  ruleSources: document.getElementById("rule-sources"),
  ruleTargets: document.getElementById("rule-targets"),
  ruleRemark: document.getElementById("rule-remark"),
  ruleHideHeader: document.getElementById("rule-hide-header"),
  queueStatus: document.getElementById("queue-status"),
  queueEntries: document.getElementById("queue-entries"),
  queueEmpty: document.getElementById("queue-empty"),
  digestStatus: document.getElementById("digest-status"),
  digestPools: document.getElementById("digest-pools"),
  digestEmpty: document.getElementById("digest-empty"),
  settingsTabs: document.getElementById("settings-tabs"),
  settingsGroups: document.getElementById("settings-groups"),
  settingsTotalCount: document.getElementById("settings-total-count"),
  settingsUnsaved: document.getElementById("settings-unsaved"),
  settingsEmpty: document.getElementById("settings-empty"),
  btnSettingsSave: document.getElementById("btn-settings-save"),
  toast: document.getElementById("toast"),
  fieldTooltip: document.getElementById("field-tooltip"),
  mediaModal: document.getElementById("media-modal"),
  mediaModalBody: document.getElementById("media-modal-body"),
  mediaModalClose: document.getElementById("media-modal-close"),
  modal: document.getElementById("modal"),
  ruleMoveModal: document.getElementById("rule-move-modal"),
  ruleMoveTitle: document.getElementById("rule-move-title"),
  ruleMoveDesc: document.getElementById("rule-move-desc"),
  ruleMoveInput: document.getElementById("rule-move-input"),
  ruleMoveApply: document.getElementById("rule-move-apply"),
  ruleMoveUp: document.getElementById("rule-move-up"),
  ruleMoveDown: document.getElementById("rule-move-down"),
  ruleMoveClose: document.getElementById("rule-move-close"),
  umoPicker: document.getElementById("umo-picker"),
  umoPickerTitle: document.getElementById("umo-picker-title"),
  umoPickerSearch: document.getElementById("umo-picker-search"),
  umoPickerBot: document.getElementById("umo-picker-bot"),
  umoPickerList: document.getElementById("umo-picker-list"),
  umoPickerHint: document.getElementById("umo-picker-hint"),
  umoPickerOk: document.getElementById("umo-picker-ok"),
  umoPickerCancel: document.getElementById("umo-picker-cancel"),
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

function textNeedsCollapse(text) {
  const value = String(text || "");
  return value.length > TEXT_COLLAPSE_CHARS || value.split(/\r?\n/).length > TEXT_COLLAPSE_LINES;
}

function collapsibleTextHtml(text, cls, key) {
  const value = String(text || "");
  if (!textNeedsCollapse(value)) {
    return `<div class="${cls}">${escapeHtml(value)}</div>`;
  }
  const expanded = state.expandedText.has(key);
  return `<div class="text-collapse is-long${expanded ? " is-expanded" : ""}">
      <div class="${cls} text-collapse-body">${escapeHtml(value)}</div>
      <button type="button" class="text-toggle-btn" data-text-toggle="${escapeHtml(key)}"
        aria-expanded="${expanded ? "true" : "false"}" title="${expanded ? "收起内容" : "展开查看完整内容"}">
        <span data-text-toggle-label>${expanded ? "收起" : "展开全文"}</span>${TEXT_TOGGLE_CHEVRON}
      </button>
    </div>`;
}

function toast(message, isError) {
  if (!message) return;
  const node = document.createElement("div");
  node.textContent = message;
  if (isError) node.className = "err";
  els.toast.appendChild(node);
  setTimeout(() => node.remove(), isError ? 5200 : 3200);
}

function positionFieldTooltip(target) {
  const tip = els.fieldTooltip;
  if (!tip || !target) return;
  const text = target.dataset.tip || "";
  if (!text) return;
  tip.textContent = text;
  tip.hidden = false;
  const rect = target.getBoundingClientRect();
  const tipRect = tip.getBoundingClientRect();
  let left = rect.left + rect.width / 2 - tipRect.width / 2;
  left = Math.max(8, Math.min(left, window.innerWidth - tipRect.width - 8));
  let top = rect.top - tipRect.height - 8;
  if (top < 8) top = Math.min(window.innerHeight - tipRect.height - 8, rect.bottom + 8);
  tip.style.left = `${Math.round(left)}px`;
  tip.style.top = `${Math.round(top)}px`;
}

function hideFieldTooltip() {
  if (els.fieldTooltip) els.fieldTooltip.hidden = true;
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

function avatarInitial(text) {
  const value = String(text || "").trim();
  return value ? value.slice(0, 1).toUpperCase() : "?";
}

function formatCountdown(dueAt) {
  const due = Number(dueAt) || 0;
  if (due <= 0) return "未排期";
  const wait = due - Date.now() / 1000;
  if (wait <= 0) return "即将发送";
  if (wait < 60) return `${Math.ceil(wait)} 秒后`;
  return `${Math.ceil(wait / 60)} 分钟后`;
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
  const platformLabel = String(info.platform_label || info.platform || "").trim();
  const platformHtml = platformLabel && platformLabel !== "默认" && platformLabel !== "default"
    ? `<span class="umo-platform">${escapeHtml(platformLabel)}</span>`
    : "";
  return (
    `<span class="umo${isPrivate ? " umo-private" : ""}" title="${escapeHtml(title)}">` +
    platformHtml +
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

function umoDisplayName(umo) {
  const info = umoInfoOf(umo);
  return String(info.user_alias || info.auto_name || info.display_name || info.session_id || umo || "").trim();
}

function chatAvatarText(umo) {
  return avatarInitial(umoDisplayName(umo));
}

function pickActiveKey(keys, current) {
  if (current && keys.includes(current)) return current;
  return keys.length ? keys[0] : "";
}

function contactRowHtml(key, active, avatar, name, sub, meta, title) {
  const subHtml = sub ? `<span class="chat-contact-sub">${escapeHtml(sub)}</span>` : "";
  const tooltip = title || [name, sub].filter(Boolean).join(" · ");
  return `
    <li>
      <button type="button" class="chat-contact${active ? " is-active" : ""}" data-chat-contact="${escapeHtml(key)}" aria-pressed="${active ? "true" : "false"}" title="${escapeHtml(tooltip)}">
        <span class="chat-contact-avatar" aria-hidden="true">${escapeHtml(avatar)}</span>
        <span class="chat-contact-main">
          <span class="chat-contact-name">${escapeHtml(name)}</span>
          ${subHtml}
        </span>
        <span class="chat-contact-meta">${escapeHtml(meta)}</span>
      </button>
    </li>`;
}

function chatScrollKey(list) {
  if (!list) return "";
  if (list.dataset.ruleKey) return `rule:${list.dataset.ruleKey}`;
  if (list.dataset.poolKey) return `pool:${list.dataset.poolKey}`;
  const conversation = list.closest ? list.closest(".chat-conversation") : null;
  if (conversation && conversation.dataset.ruleKey) return `rule:${conversation.dataset.ruleKey}`;
  return "";
}

function captureChatScroll(root) {
  if (!root) return null;
  const list = root.querySelector(".chat-conversation .chat-list");
  const contacts = root.querySelector(".chat-contact-list");
  if (!list && !contacts) return null;
  return {
    key: chatScrollKey(list),
    listTop: list ? list.scrollTop : 0,
    listAtBottom: list ? list.scrollHeight - list.clientHeight - list.scrollTop <= 4 : false,
    contactsTop: contacts ? contacts.scrollTop : 0,
  };
}

function restoreChatScroll(root, snapshot) {
  if (!root || !snapshot) return;
  const list = root.querySelector(".chat-conversation .chat-list");
  if (list && chatScrollKey(list) === snapshot.key) {
    list.scrollTop = snapshot.listAtBottom ? list.scrollHeight : snapshot.listTop;
  }
  const contacts = root.querySelector(".chat-contact-list");
  if (contacts) contacts.scrollTop = snapshot.contactsTop;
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
  // 正常运行时不留状态标签（标题旁边不需要再重复一句「运行中」），
  // 只在暂停 / 连不上这类需要提醒时才显示
  const visible = kind !== "ok" && Boolean(text);
  els.statusPill.classList.toggle("is-ok", kind === "ok");
  els.statusPill.classList.toggle("is-warn", kind === "warn");
  els.statusPill.classList.toggle("is-bad", kind === "bad");
  els.statusPill.hidden = !visible;
  els.statusText.textContent = text || "";
}

function updateStatusPill() {
  const queueDisabled = Boolean(state.queue && state.queue.enabled === false);
  if (state.queue && state.queue.paused) setStatus("warn", "队列已暂停");
  else if (queueDisabled) setStatus("warn", "队列已停用");
  else setStatus("ok", "运行中");
  const digestPaused = Boolean(state.digest && state.digest.paused);
  const digestDisabled = Boolean(state.digest && state.digest.enabled === false);
  const digestLabel = digestPaused ? "汇总已暂停" : (digestDisabled ? "汇总已停用" : "");
  if (els.digestStatusPill) {
    els.digestStatusPill.hidden = !digestLabel;
    els.digestStatusPill.classList.toggle("is-warn", Boolean(digestLabel));
  }
  if (els.digestStatusText) {
    els.digestStatusText.textContent = digestLabel;
  }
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
    state.defaultCooldown = Number(data.default_cooldown || 0);
    state.defaultHideHeader = Boolean(data.default_hide_header);
    state.umoInfo = { ...state.umoInfo, ...(data.umo_info || {}) };
    if (!state.chatSideLoaded) {
      const savedSide = data.ui && data.ui.chat_side;
      if (savedSide === "left" || savedSide === "right") state.chatSide = savedSide;
      state.chatSideLoaded = true;
      applyChatSide();
    }
    if (!state.recordMergePoolsLoaded) {
      const savedMerge = data.ui && data.ui.records_merge_pools;
      if (typeof savedMerge === "boolean") state.recordMergePools = savedMerge;
      state.recordMergePoolsLoaded = true;
      if (els.recordMergePools) els.recordMergePools.checked = state.recordMergePools;
      state.recordSignature = "";
    }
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
    const params = { limit: 500 };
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
    if (document.hidden || state.busy || state.graphDrag || state.graphPan || state.dragActive) return;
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
  const sub = card.sub ? `<div class="stat-sub">${escapeHtml(card.sub)}</div>` : "";
  const clickable = Boolean(card.action);
  const attrs = clickable
    ? ` data-stat-action="${escapeHtml(card.action)}"${card.actionArg ? ` data-stat-arg="${escapeHtml(card.actionArg)}"` : ""}`
      + `${card.actionFilter ? ` data-stat-filter="${escapeHtml(card.actionFilter)}"` : ""}`
      + ` role="button" tabindex="0" title="${escapeHtml(card.actionHint || "点击操作")}"`
    : "";
  const cls = `stat ${card.tone || ""}${clickable ? " stat-clickable" : ""}`;
  return `
    <div class="${cls}"${attrs}>
      <div class="stat-label">${escapeHtml(card.label)}</div>
      <div class="stat-value">${escapeHtml(card.value)}</div>
      ${sub}
    </div>`;
}

/* ---- 可直接改的配置卡（队列 / 汇总页共用） ---- */

function inlineSettingControl(field) {
  // 复用全局设置页的控件形态，但带独立的 data-inline-key，避免与设置页串值
  const key = escapeHtml(field.key);
  if (field.type === "bool") {
    return `<label class="stat-switch">
        <input type="checkbox" data-inline-key="${key}"${field.value ? " checked" : ""} />
        <span class="stat-switch-track" aria-hidden="true"></span>
        <span class="stat-switch-text">${field.value ? "已启用" : "已停用"}</span>
      </label>`;
  }
  if (field.type === "int") {
    return `<input class="input stat-input" type="number" data-inline-key="${key}"
        min="${Number(field.min ?? 0)}" max="${Number(field.max ?? 1000000)}" step="1"
        value="${escapeHtml(String(field.value ?? 0))}" />`;
  }
  if (field.type === "select") {
    const options = (field.options || []).map((option, index) => {
      const text = (field.labels || [])[index] || option;
      const selected = String(field.value ?? "") === String(option) ? " selected" : "";
      return `<option value="${escapeHtml(option)}"${selected}>${escapeHtml(text)}</option>`;
    }).join("");
    return `<select class="select stat-input" data-inline-key="${key}">${options}</select>`;
  }
  return `<input class="input stat-input" type="text" data-inline-key="${key}"
      value="${escapeHtml(String(field.value ?? ""))}" />`;
}

function inlineSettingDisplay(field) {
  if (field.type === "select") {
    const index = (field.options || []).indexOf(String(field.value ?? ""));
    return (field.labels || [])[index] || String(field.value ?? "—");
  }
  return String(field.value ?? "");
}

function fieldHelpHtml(hint) {
  const text = String(hint || "").trim();
  if (!text) return "";
  return `<span class="field-help" tabindex="0" role="img" aria-label="说明：${escapeHtml(text)}" data-tip="${escapeHtml(text)}">?</span>`;
}

function inlineSettingCard(field) {
  const tone = field.type === "bool" ? (field.value ? "ok" : "warn") : "";
  const title = `<div class="stat-label">${escapeHtml(field.label)}${fieldHelpHtml(field.hint)}</div>`;
  if (field.type === "bool") {
    return `
      <div class="stat stat-editable ${tone}" data-inline-field="${escapeHtml(field.key)}">
        ${title}
        ${inlineSettingControl(field)}
      </div>`;
  }
  // 数字 / 下拉 / 文本：平时只显示当前值，点一下才展开输入框
  return `
    <div class="stat stat-editable stat-editable-value" data-inline-field="${escapeHtml(field.key)}"
        data-inline-edit="1" data-inline-orig="${escapeHtml(String(field.value ?? ""))}"
        role="button" tabindex="0" title="点击修改">
      ${title}
      <div class="stat-value" data-inline-display>${escapeHtml(inlineSettingDisplay(field))}</div>
      ${inlineSettingControl(field)}
    </div>`;
}

function inlineSettingsHtml(fields, fallbackCards, title, toggleKey = "", expanded = false) {
  const list = Array.isArray(fields) ? fields : [];
  if (list.length === 0) return fallbackCards.map(statCard).join("");
  // 同类控件排在一起：开关 → 下拉 → 数字 → 文本，同类型内保持设置页的原顺序。
  // 两个开关卡挨着，不会再被一张写满文本的卡片隔开。
  const weight = { bool: 0, select: 1, int: 2, text: 3 };
  const ordered = list
    .map((field, index) => ({ field, index }))
    .sort((a, b) => {
      const wa = weight[a.field.type];
      const wb = weight[b.field.type];
      const diff = (wa === undefined ? 9 : wa) - (wb === undefined ? 9 : wb);
      return diff !== 0 ? diff : a.index - b.index;
    })
    .map((item) => item.field);
  // 开关 / 下拉是策略选择，数字是数值调节：分两组放进同一个设置面板，组内用细线分格
  const choices = ordered.filter((field) => field.type === "bool" || field.type === "select");
  const numbers = ordered.filter((field) => field.type !== "bool" && field.type !== "select");
  const gridHtml = (items) => {
    if (items.length === 0) return "";
    const cols = Math.min(items.length, 4);
    return `<div class="config-grid" style="--config-cols:${cols}">${items.map(inlineSettingCard).join("")}</div>`;
  };
  const safeTitle = escapeHtml(title || "设置");
  const toggleHtml = numbers.length === 0 || !toggleKey
    ? ""
    : `<button class="config-toggle" type="button" data-config-toggle="${escapeHtml(toggleKey)}"
        aria-expanded="${expanded ? "true" : "false"}"
        title="${expanded ? "收起数值设置" : "展开数值设置"}">
        <span>${expanded ? "收起" : "更多设置"}</span>
        <span class="config-toggle-count">${numbers.length}</span>
        <svg class="config-toggle-chevron" viewBox="0 0 24 24" width="12" height="12" fill="none"
          stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>
      </button>`;
  return `
    <section class="config-panel" aria-label="${safeTitle}">
      <div class="config-panel-head">
        <div class="config-panel-heading">
          <span class="config-panel-title">${safeTitle}</span>
          <span class="hint config-panel-tip">点配置项即可修改</span>
        </div>
        ${toggleHtml}
      </div>
      ${gridHtml(choices)}
      ${expanded ? gridHtml(numbers) : ""}
    </section>`;
}

function collectInlineValues(root, fields) {
  const values = {};
  if (!root) return values;
  for (const field of fields || []) {
    const el = root.querySelector(`[data-inline-key="${field.key}"]`);
    if (!el) continue;
    if (field.type === "bool") values[field.key] = Boolean(el.checked);
    else if (field.type === "int") {
      const n = Number(el.value);
      values[field.key] = Number.isFinite(n) ? Math.floor(n) : 0;
    } else values[field.key] = el.value;
  }
  return values;
}

function bindInlineSettings(root, getFields) {
  // 平时只显示值；点一下卡片才展开控件。开关与下拉选完立刻保存，
  // 数字与文本框失焦 / 回车保存，Esc 取消
  if (!root) return;
  root.addEventListener("click", (event) => {
    const toggle = event.target.closest ? event.target.closest("[data-config-toggle]") : null;
    if (!toggle) return;
    const key = toggle.dataset.configToggle;
    if (key === "queue") {
      state.queueAdvancedOpen = !state.queueAdvancedOpen;
      renderQueue();
    } else if (key === "digest") {
      state.digestAdvancedOpen = !state.digestAdvancedOpen;
      renderDigest();
    }
  });
  const cardOf = (event) => (event.target.closest ? event.target.closest("[data-inline-edit]") : null);
  const enterEdit = (card) => {
    if (!card || card.classList.contains("is-editing")) return;
    card.classList.add("is-editing");
    const control = card.querySelector("[data-inline-key]");
    if (control && card.dataset.inlineOrig !== undefined) control.value = card.dataset.inlineOrig;
    if (control && typeof control.focus === "function") {
      control.focus();
      if (typeof control.select === "function") control.select();
    }
  };
  const leaveEdit = (card) => {
    if (!card) return;
    card.classList.remove("is-editing");
    const control = card.querySelector("[data-inline-key]");
    // 丢弃未保存的输入，回到卡面显示的原值
    if (control && card.dataset.inlineOrig !== undefined) control.value = card.dataset.inlineOrig;
  };
  const commit = async () => {
    if (root.dataset.inlineCommitting === "1") return;
    const fields = getFields() || [];
    const values = collectInlineValues(root, fields);
    if (Object.keys(values).length === 0) return;
    root.dataset.inlineCommitting = "1";
    try {
      const result = await apiPost("panel/action", { action: "settings_update", values });
      toast((result && result.message) || "已保存");
      await refreshAll();
    } catch (error) {
      toast(`保存失败：${errorMessage(error)}`, true);
      await refreshAll();
    } finally {
      delete root.dataset.inlineCommitting;
    }
  };
  root.addEventListener("click", (event) => {
    const card = cardOf(event);
    if (!card || card.classList.contains("is-editing")) return;
    enterEdit(card);
  });
  root.addEventListener("keydown", (event) => {
    const card = cardOf(event);
    const el = event.target.closest ? event.target.closest("[data-inline-key]") : null;
    if (event.key === "Escape") {
      if (!card) return;
      event.preventDefault();
      leaveEdit(card);
      return;
    }
    if (event.key === "Enter" || event.key === " ") {
      // 卡片获得焦点时回车 / 空格展开编辑框
      if (card && !card.classList.contains("is-editing") && !el) {
        event.preventDefault();
        enterEdit(card);
        return;
      }
      if (el && el.tagName === "INPUT") {
        event.preventDefault();
        commit();
      }
    }
  });
  root.addEventListener("change", (event) => {
    const el = event.target.closest ? event.target.closest("[data-inline-key]") : null;
    if (!el) return;
    const type = el.type === "checkbox" || el.tagName === "SELECT" ? "immediate" : "deferred";
    if (type === "immediate") {
      commit();
      const card = cardOf(event);
      if (card) card.classList.remove("is-editing");
    }
  });
  root.addEventListener("focusout", (event) => {
    const el = event.target.closest ? event.target.closest("[data-inline-key]") : null;
    if (!el || el.type === "checkbox" || el.tagName === "SELECT") return;
    const card = cardOf(event);
    if (!card) return;
    card.classList.remove("is-editing");
    if (card.dataset.inlineOrig !== undefined && el.value === card.dataset.inlineOrig) return;
    commit();
  });
}

function inlineEditingActive(root) {
  // 有设置卡正在编辑时不要重绘这块：innerHTML 重建会把未提交的输入和焦点一起丢掉
  if (!root) return false;
  if (root.querySelector && root.querySelector("[data-inline-edit].is-editing")) return true;
  const active = document.activeElement;
  return Boolean(
    active && active.closest && root.contains(active) && active.closest("[data-inline-edit]")
  );
}

function setCount(element, value) {
  if (!element) return;
  element.textContent = value > 0 ? String(value) : "";
}

function applyRecordFilter(status) {
  // 与「转发记录」页的筛选 chip 保持一致：概览卡点进去就是筛选后的列表
  state.recordStatus = status;
  if (els.recordFilters) {
    for (const chip of els.recordFilters.querySelectorAll(".chip[data-status]")) {
      chip.classList.toggle("on", chip.dataset.status === status);
    }
  }
}

function handleStatAction(card) {
  if (!card) return;
  const action = card.dataset.statAction;
  if (action === "tab") {
    const target = card.dataset.statArg || "graph";
    const filter = card.dataset.statFilter || "";
    if (filter) applyRecordFilter(filter);
    switchTab(target);
    if (filter) loadRecords();
    return;
  }
  if (action === "queue-pause") {
    const paused = Boolean(state.queue && state.queue.paused);
    performAction(paused ? "queue_resume" : "queue_pause");
    return;
  }
  if (action === "digest-pause") {
    const paused = Boolean(state.digest && state.digest.paused);
    performAction(paused ? "digest_resume" : "digest_pause");
  }
}

function bindStatCards(root) {
  // 卡片点击 / 回车即执行动作：概览卡跳转到对应标签页，队列 / 汇总页的状态卡直接操作
  const target = root || els.stats;
  if (!target) return;
  const pick = (event) => (event.target.closest ? event.target.closest(".stat-clickable") : null);
  target.addEventListener("click", (event) => handleStatAction(pick(event)));
  target.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    const card = pick(event);
    if (!card) return;
    event.preventDefault();
    handleStatAction(card);
  });
}

function renderStats() {
  const stats = state.stats;
  if (!stats) {
    els.stats.innerHTML = "";
    return;
  }
  const queueDisabled = Boolean(state.queue && state.queue.enabled === false);
  const digestDisabled = Boolean(state.digest && state.digest.enabled === false);
  const cards = [
    {
      label: "转发规则",
      value: `${stats.rules_enabled}/${stats.rules_total}`,
      action: "tab",
      actionArg: "graph",
      actionHint: "打开节点图管理规则",
      tone: "info",
    },
    {
      label: "发送队列积压",
      value: String(stats.queue_pending ?? 0),
      sub: stats.queue_paused ? "已暂停" : (queueDisabled ? "已停用" : ""),
      action: "tab",
      actionArg: "queue",
      actionHint: "打开发送队列",
      tone: (stats.queue_paused || queueDisabled) ? "warn" : "",
    },
    {
      label: "定时汇总待发",
      value: String(stats.digest_pending ?? 0),
      sub: stats.digest_paused ? "已暂停" : (digestDisabled ? "已停用" : ""),
      action: "tab",
      actionArg: "digest",
      actionHint: "打开定时汇总",
      tone: (stats.digest_paused || digestDisabled) ? "warn" : (stats.digest_pending > 0 ? "info" : ""),
    },
    {
      label: "累计已发送",
      value: String(stats.sent ?? 0),
      action: "tab",
      actionArg: "records",
      actionHint: "在转发记录里筛选已发送",
      actionFilter: "sent",
      tone: "ok",
    },
    {
      label: "累计失败",
      value: String(stats.failed ?? 0),
      action: "tab",
      actionArg: "records",
      actionHint: "在转发记录里筛选失败",
      actionFilter: "failed",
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

function statusIcon(status) {
  const cls = `record-outcome-icon ${escapeHtml(status)}`;
  if (status === "sent") {
    return `<span class="${cls}" aria-hidden="true"><svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><path d="m5 12.5 4.5 4.5L19 7"/></svg></span>`;
  }
  if (status === "failed") {
    return `<span class="${cls}" aria-hidden="true"><svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round"><path d="M6 6l12 12M18 6 6 18"/></svg></span>`;
  }
  return `<span class="${cls}" aria-hidden="true"><svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="8"/><path d="M12 8v4l2.5 1.5"/></svg></span>`;
}

function groupRecordsByMessage(rows) {
  const map = new Map();
  for (const rec of rows) {
    const key = rec.trace_id || `solo:${rec.id}`;
    let group = map.get(key);
    if (!group) {
      group = {
        key,
        source: rec.source || "",
        summary: rec.summary || "",
        records: [],
        rules: new Map(),
        media: [],
        mediaRecordId: null,
        contentTypes: new Set(),
        lastTs: 0,
      };
      map.set(key, group);
    }
    if (!group.source && rec.source) group.source = rec.source;
    if (!group.summary && rec.summary) group.summary = rec.summary;
    if (rec.rule_label || rec.rule_name) {
      group.rules.set(rec.rule_label || "", rec.rule_name || "");
    }
    if (!group.mediaRecordId && Array.isArray(rec.media) && rec.media.length) {
      group.media = rec.media;
      group.mediaRecordId = rec.id;
    }
    for (const key of rec.content_types || []) {
      group.contentTypes.add(key);
    }
    if ((rec.ts || 0) > group.lastTs) group.lastTs = rec.ts || 0;
    group.records.push(rec);
  }
  const catalogKeys = (state.contentCatalog || []).map((ct) => ct.key);
  return Array.from(map.values())
    .map((group) => ({
      ...group,
      contentTypes: catalogKeys.filter((key) => group.contentTypes.has(key)),
    }))
    .sort((a, b) => b.lastTs - a.lastTs);
}

function recordTypeBadges(keys) {
  return (Array.isArray(keys) ? keys : []).map((key) => {
    const label = ((state.contentCatalog || []).find((ct) => ct.key === key) || {}).label || key;
    return `<span class="record-msg-type">${escapeHtml(label)}</span>`;
  }).join("");
}

function recordChatPreviewHtml(preview, recordId) {
  const nodes = preview && Array.isArray(preview.nodes) ? preview.nodes : [];
  if (nodes.length === 0) return "";
  const nodeHtml = nodes.map((node, index) => {
    const mediaList = Array.isArray(node.media) ? node.media : [];
    const mediaHtml = mediaList.length && recordId
      ? `<div class="record-media record-chat-media">${mediaList.map((item) => mediaItemHtml({ record: recordId }, item)).join("")}</div>`
      : "";
    const textKey = `rn:${recordId || "solo"}:${index}`;
    return `
    <div class="record-chat-node">
      <span class="record-chat-sender">${escapeHtml(node.name || "未知发送者")}</span>
      <div class="record-chat-content">
        ${collapsibleTextHtml(node.text || "（无内容）", "record-chat-text", textKey)}
        ${mediaHtml}
      </div>
    </div>`;
  }).join("");
  return `
    <div class="record-chat-preview">
      <div class="record-chat-preview-head">
        <span>聊天记录内容 · ${nodes.length} 条</span>
        ${preview.truncated ? `<span class="record-chat-note">仅显示前 ${nodes.length} 条</span>` : ""}
      </div>
      <div class="record-chat-preview-list">${nodeHtml}</div>
    </div>`;
}

function recordChatPreviewFields(rec) {
  const previewHtml = recordChatPreviewHtml(rec && rec.forward_preview, rec && rec.id);
  const summary = String((rec && rec.summary) || "（无摘要）");
  const onlyChatSummary = Boolean(previewHtml)
    && /^(?:聊天记录[：:]\s*)?\[?聊天记录\]?$/.test(summary.trim());
  return { previewHtml, summary, onlyChatSummary };
}

function recordChatPreviewMediaIndices(preview) {
  const indices = new Set();
  for (const node of (preview && preview.nodes) || []) {
    for (const item of (node && node.media) || []) {
      const index = Number(item && item.index);
      if (Number.isInteger(index)) indices.add(index);
    }
  }
  return indices;
}

function groupRecordsForDisplay(rows) {
  if (!state.recordMergePools) return groupRecordsByMessage(rows);
  const pendingByPool = new Map();
  const batches = new Map();
  const rest = [];
  const historical = [];
  const historyDetail = /^随定时汇总记录发出（本批 \d+ 条）$/;
  const makeGroup = (key, kind, extra = {}) => ({
    key,
    kind,
    source: "",
    summary: "",
    records: [],
    rules: new Map(),
    media: [],
    mediaRecordId: null,
    contentTypes: new Set(),
    lastTs: 0,
    ...extra,
  });
  const addToGroup = (group, rec) => {
    if (!group.source && rec.source) group.source = rec.source;
    if (!group.summary && rec.summary) group.summary = rec.summary;
    if (rec.rule_label || rec.rule_name) group.rules.set(rec.rule_label || "", rec.rule_name || "");
    if (!group.mediaRecordId && Array.isArray(rec.media) && rec.media.length) {
      group.media = rec.media;
      group.mediaRecordId = rec.id;
    }
    for (const key of rec.content_types || []) group.contentTypes.add(key);
    if ((rec.ts || 0) > group.lastTs) group.lastTs = rec.ts || 0;
    group.records.push(rec);
  };
  for (const rec of rows) {
    if (rec.status === "pooled" && rec.via === "digest" && rec.pool_key) {
      const key = `pool:${rec.pool_key}`;
      let group = pendingByPool.get(key);
      if (!group) {
        group = makeGroup(key, "pool", { poolKey: rec.pool_key });
        pendingByPool.set(key, group);
      }
      addToGroup(group, rec);
      continue;
    }
    if (rec.via === "digest" && rec.digest_batch) {
      const key = `batch:${rec.digest_batch}`;
      let group = batches.get(key);
      if (!group) {
        group = makeGroup(key, "batch", {
          batchKey: rec.digest_batch,
          poolKey: rec.pool_key || "",
        });
        batches.set(key, group);
      }
      addToGroup(group, rec);
      continue;
    }
    if (rec.via === "digest"
      && (rec.status === "sent" || rec.status === "failed")
      && rec.pool_key
      && historyDetail.test(String(rec.detail || ""))) {
      historical.push(rec);
      continue;
    }
    rest.push(rec);
  }
  // 旧版记录还没有 digest_batch：按「同池 + 相同本批说明 + 几秒内」近似归回同一批。
  historical.sort((a, b) => (a.ts || 0) - (b.ts || 0));
  const historyGroups = [];
  for (const rec of historical) {
    const last = historyGroups[historyGroups.length - 1];
    const sameBatch = last
      && last.poolKey === (rec.pool_key || "")
      && last.detail === String(rec.detail || "")
      && last.status === rec.status
      && (rec.ts || 0) - last.closedTs <= 3;
    if (sameBatch) {
      addToGroup(last, rec);
      last.closedTs = rec.ts || last.closedTs;
      continue;
    }
    const group = makeGroup(`batch-history:${rec.pool_key || ""}:${rec.id}`, "batch", {
      poolKey: rec.pool_key || "",
      detail: String(rec.detail || ""),
      status: rec.status,
      closedTs: rec.ts || 0,
    });
    addToGroup(group, rec);
    historyGroups.push(group);
  }
  const catalogKeys = (state.contentCatalog || []).map((ct) => ct.key);
  const groups = [...pendingByPool.values(), ...batches.values(), ...historyGroups];
  for (const group of groups) {
    group.contentTypes = catalogKeys.filter((key) => group.contentTypes.has(key));
  }
  return [...groups, ...groupRecordsByMessage(rest)]
    .sort((a, b) => (b.lastTs || 0) - (a.lastTs || 0));
}

function recordOutcomeRow(rec, showRule, showTarget = true) {
  const status = String(rec.status || "");
  const viaText = VIA_TEXT[rec.via] || rec.via || "—";
  const ruleText = [rec.rule_label, rec.rule_name].filter(Boolean).join(" ");
  const ruleHtml = showRule && ruleText
    ? `<span class="record-outcome-rule">${escapeHtml(ruleText)}</span>`
    : "";
  const detailHtml = rec.detail
    ? `<span class="record-detail${status === "failed" ? " is-error" : ""}">${escapeHtml(rec.detail)}</span>`
    : "";
  if (!showTarget) {
    // 单目标记录：目标会话已在详情头部「来源 → 目标」展示，这里不再重复目标会话块
    return `
      <li class="record-outcome ${escapeHtml(status)}">
        ${statusIcon(status)}
        <div class="record-outcome-main">
          <div class="record-outcome-head">
            ${statusBadge(status)}
            <span class="tag">${escapeHtml(viaText)}</span>
            ${ruleHtml}
            ${detailHtml}
            <span class="spacer"></span>
            <span class="record-time">${escapeHtml(formatTs(rec.ts))}</span>
          </div>
        </div>
      </li>`;
  }
  return `
    <li class="record-outcome ${escapeHtml(status)}">
      ${statusIcon(status)}
      <div class="record-outcome-main">
        <div class="record-outcome-head">
          ${umoStack([rec.target])}
          <span class="spacer"></span>
          <span class="record-time">${escapeHtml(formatTs(rec.ts))}</span>
        </div>
        <div class="record-outcome-meta">
          ${statusBadge(status)}
          <span class="tag">${escapeHtml(viaText)}</span>
          ${ruleHtml}
          ${detailHtml}
        </div>
      </div>
    </li>`;
}

function recordGroupStats(group) {
  const total = group.records.length;
  const sent = group.records.filter((rec) => rec.status === "sent").length;
  const failed = group.records.filter((rec) => rec.status === "failed").length;
  const pending = total - sent - failed;
  const tone = failed > 0 ? "failed" : pending > 0 ? "pending" : "sent";
  const statParts = [`${total} 个目标`];
  if (sent) statParts.push(`成功 ${sent}`);
  if (failed) statParts.push(`失败 ${failed}`);
  if (pending) statParts.push(`待发 ${pending}`);
  return { total, sent, failed, pending, tone, statParts };
}

function recordRuleBadges(group) {
  return Array.from(group.rules.entries()).map(([label, name]) => {
    const parts = [];
    if (label) parts.push(`<span class="rule-id">${escapeHtml(label)}</span>`);
    if (name) parts.push(`<span>${escapeHtml(name)}</span>`);
    return parts.length ? `<span class="record-msg-rule">${parts.join("")}</span>` : "";
  }).filter(Boolean).join("");
}

function recordListItem(group, active) {
  const stats = recordGroupStats(group);
  const rules = recordRuleBadges(group);
  if (group.kind === "pool" || group.kind === "batch") {
    const isPool = group.kind === "pool";
    const target = (group.records.find((rec) => rec.target) || {}).target || "";
    const targetName = umoDisplayName(target) || target || "未知目标";
    const sourceCount = new Set(group.records.map((rec) => rec.source).filter(Boolean)).size;
    const chip = isPool ? "汇总池" : "合并批次";
    const summaryText = isPool
      ? `整池待发 · ${group.records.length} 条消息`
      : (stats.failed > 0 ? `合并批次 · ${group.records.length} 条消息（失败）` : `合并批次 · ${group.records.length} 条消息`);
    const metaRight = isPool
      ? `${sourceCount} 个来源 · 待发 ${group.records.length}`
      : stats.statParts.join(" · ");
    return `
      <li>
        <button type="button" class="record-row tone-${stats.tone}${active ? " is-active" : ""}"
          data-record-key="${escapeHtml(group.key)}" aria-pressed="${active ? "true" : "false"}"
          title="${escapeHtml(`${formatTs(group.lastTs)} · ${chip} ${group.records.length} 条消息 → ${targetName}`)}">
          <span class="record-row-head">
            <span class="record-time">${escapeHtml(formatTs(group.lastTs))}</span>
            <span class="record-row-rules">${rules || '<span class="muted">未匹配规则</span>'}<span class="record-pool-chip">${chip}</span></span>
          </span>
          <span class="record-row-summary">${escapeHtml(summaryText)}</span>
          <span class="record-row-meta">
            <span>${escapeHtml(targetName)}</span>
            <span>${escapeHtml(metaRight)}</span>
          </span>
        </button>
      </li>`;
  }
  const sourceName = umoDisplayName(group.source) || "未知来源";
  return `
    <li>
      <button type="button" class="record-row tone-${stats.tone}${active ? " is-active" : ""}"
        data-record-key="${escapeHtml(group.key)}" aria-pressed="${active ? "true" : "false"}"
        title="${escapeHtml(`${formatTs(group.lastTs)} · ${group.summary || "（无摘要）"}`)}">
        <span class="record-row-head">
          <span class="record-time">${escapeHtml(formatTs(group.lastTs))}</span>
          <span class="record-row-rules">${rules || '<span class="muted">未匹配规则</span>'}</span>
        </span>
        <span class="record-row-summary">${escapeHtml(group.summary || "（无摘要）")}</span>
        <span class="record-row-meta">
          <span>${escapeHtml(sourceName)}</span>
          <span>${escapeHtml(stats.statParts.join(" · "))}</span>
        </span>
      </button>
    </li>`;
}

function recordPoolDetailCard(group) {
  const isPool = group.kind === "pool";
  const stats = recordGroupStats(group);
  const rules = recordRuleBadges(group);
  const sources = Array.from(new Set(group.records.map((rec) => rec.source).filter(Boolean)));
  const targets = Array.from(new Set(group.records.map((rec) => rec.target).filter(Boolean)));
  const items = group.records.slice().sort((a, b) => (a.ts || 0) - (b.ts || 0));
  const chip = isPool ? "汇总池" : "合并批次";
  const outcomeStatus = isPool ? "pooled" : (stats.failed > 0 ? "failed" : "sent");
  const outcomeDetail = isPool
    ? `等待定时汇总 · 池内 ${items.length} 条消息`
    : ((group.records.find((rec) => rec.detail) || {}).detail
      || (outcomeStatus === "sent" ? `随定时汇总记录发出（本批 ${items.length} 条）` : "合并记录发送失败"));
  const itemsHtml = items.map((rec) => {
    const typeBadges = recordTypeBadges(rec.content_types);
    const chatFields = recordChatPreviewFields(rec);
    const previewMedia = recordChatPreviewMediaIndices(rec.forward_preview);
    const visibleMedia = (Array.isArray(rec.media) ? rec.media : [])
      .filter((item) => !previewMedia.has(Number(item && item.index)));
    const mediaHtml = visibleMedia.length
      ? mediaItemsHtml(visibleMedia, { record: rec.id })
      : "";
    const sourceName = umoDisplayName(rec.source) || rec.source || "未知来源";
    return `
      <div class="record-pool-item">
        <div class="record-pool-item-head">
          <span class="record-time">${escapeHtml(formatTs(rec.ts))}</span>
          <span class="record-pool-source">${escapeHtml(sourceName)}</span>
          ${typeBadges ? `<span class="record-msg-types">${typeBadges}</span>` : ""}
        </div>
        ${chatFields.onlyChatSummary ? "" : collapsibleTextHtml(chatFields.summary, "record-msg-text", `rp:${rec.id || ""}`)}
        ${chatFields.previewHtml}
        ${mediaHtml}
      </div>`;
  }).join("");
  return `
    <article class="record-message msg-card records-detail-card tone-${stats.tone}">
      <div class="record-detail-head">
        <div class="record-detail-head-top">
          <span class="record-time">${escapeHtml(formatTs(group.lastTs))}</span>
          <span class="record-msg-rules">${rules || '<span class="muted">未匹配规则</span>'}</span>
          <span class="record-pool-chip">${chip}</span>
        </div>
        <div class="record-detail-route">
          <span class="record-route-side">
            <span class="route-side-label">来源</span>
            ${umoStack(sources)}
          </span>
          <span class="record-route-arrow" aria-hidden="true">→</span>
          <span class="record-route-side">
            <span class="route-side-label">目标</span>
            ${umoStack(targets)}
          </span>
        </div>
      </div>
      <div class="record-msg-body record-pool-body">
        <div class="record-pool-title">${isPool ? "池内消息" : "批次内消息"} · ${items.length} 条</div>
        <div class="record-pool-list">${itemsHtml}</div>
      </div>
      <div class="record-msg-results">
        <div class="record-results-head">
          <span class="record-results-title">转发结果</span>
          <span class="record-results-stat">${escapeHtml(stats.statParts.join(" · "))}</span>
        </div>
        <ul class="record-outcomes">
          <li class="record-outcome ${escapeHtml(outcomeStatus)}">
            ${statusIcon(outcomeStatus)}
            <div class="record-outcome-main">
              <div class="record-outcome-head">
                ${statusBadge(outcomeStatus)}
                <span class="tag">定时汇总</span>
                <span class="record-detail${outcomeStatus === "failed" ? " is-error" : ""}">${escapeHtml(outcomeDetail)}</span>
                <span class="spacer"></span>
                <span class="record-time">${escapeHtml(formatTs(group.lastTs))}</span>
              </div>
            </div>
          </li>
        </ul>
      </div>
    </article>`;
}

function recordDetailCard(group) {
  if (group.kind === "pool" || group.kind === "batch") return recordPoolDetailCard(group);
  const stats = recordGroupStats(group);
  const rules = recordRuleBadges(group);
  const multiRules = group.rules.size > 1;
  const typeBadges = (group.contentTypes || [])
    .map((key) => {
      const label = ((state.contentCatalog || []).find((ct) => ct.key === key) || {}).label || key;
      return `<span class="record-msg-type">${escapeHtml(label)}</span>`;
    }).join("");
  const targets = Array.from(new Set(group.records.map((rec) => rec.target).filter(Boolean)));
  const showOutcomeTarget = targets.length > 1;
  const previewRecord = group.records.find((rec) => rec && rec.forward_preview
    && Array.isArray(rec.forward_preview.nodes) && rec.forward_preview.nodes.length) || null;
  const chatFields = recordChatPreviewFields({
    id: previewRecord ? previewRecord.id : null,
    summary: group.summary,
    forward_preview: previewRecord ? previewRecord.forward_preview : null,
  });
  const previewMedia = recordChatPreviewMediaIndices(previewRecord && previewRecord.forward_preview);
  const visibleGroupMedia = previewRecord && group.mediaRecordId === previewRecord.id
    ? (group.media || []).filter((item) => !previewMedia.has(Number(item && item.index)))
    : (group.media || []);
  const visibleMediaHtml = group.mediaRecordId && visibleGroupMedia.length
    ? mediaItemsHtml(visibleGroupMedia, { record: group.mediaRecordId })
    : "";
  return `
    <article class="record-message msg-card records-detail-card tone-${stats.tone}">
      <div class="record-detail-head">
        <div class="record-detail-head-top">
          <span class="record-time">${escapeHtml(formatTs(group.lastTs))}</span>
          <span class="record-msg-rules">${rules || '<span class="muted">未匹配规则</span>'}</span>
        </div>
        <div class="record-detail-route">
          <span class="record-route-side">
            <span class="route-side-label">来源</span>
            ${umoStack([group.source])}
          </span>
          <span class="record-route-arrow" aria-hidden="true">→</span>
          <span class="record-route-side">
            <span class="route-side-label">目标</span>
            ${umoStack(targets)}
          </span>
        </div>
      </div>
      <div class="record-msg-body">
        ${typeBadges ? `<div class="record-msg-types record-detail-types">${typeBadges}</div>` : ""}
        ${chatFields.onlyChatSummary ? "" : collapsibleTextHtml(chatFields.summary, "record-msg-text", `r:${group.key || ""}`)}
        ${chatFields.previewHtml}
        ${visibleMediaHtml}
      </div>
      <div class="record-msg-results">
        <div class="record-results-head">
          <span class="record-results-title">转发结果</span>
          <span class="record-results-stat">${escapeHtml(stats.statParts.join(" · "))}</span>
        </div>
        <ul class="record-outcomes">
          ${group.records.map((rec) => recordOutcomeRow(rec, multiRules, showOutcomeTarget)).join("")}
        </ul>
      </div>
    </article>`;
}

function recordDetailPlaceholder() {
  return `
    <div class="records-detail-empty">
      <div class="empty-icon" aria-hidden="true">◧</div>
      <b>选择一条记录查看详情</b>
      <span>左侧列表按时间倒序展示；点击任意一条，这里会显示它的来源、内容摘要、媒体与各出口结果。</span>
    </div>`;
}

function applyChatSide() {
  const side = state.chatSide === "right" ? "right" : "left";
  state.chatSide = side;
  document.body.dataset.chatSide = side;
  const label = side === "right" ? "气泡靠右" : "气泡靠左";
  for (const button of document.querySelectorAll("[data-chat-side-toggle]")) {
    button.setAttribute("aria-pressed", side === "right" ? "true" : "false");
    const text = button.querySelector(".chat-side-label");
    if (text) text.textContent = label;
  }
}

const RECORD_STATUS_LABEL = { all: "", pending: "待发送", sent: "已发送", failed: "失败" };

function updateRecordsClearLabel() {
  if (!els.btnRecordsClear) return;
  const label = RECORD_STATUS_LABEL[state.recordStatus] || "";
  els.btnRecordsClear.textContent = label ? `清空${label}记录` : "清空记录";
  els.btnRecordsClear.title = label ? `只清空当前筛选（${label}）的记录` : "清空全部转发记录";
}

function updateRecordsEmptyText() {
  if (!els.recordEmpty) return;
  const label = RECORD_STATUS_LABEL[state.recordStatus] || "";
  const hasFilter = Boolean(label || state.recordKeyword);
  els.recordEmpty.innerHTML = hasFilter
    ? `<div class="empty-icon" aria-hidden="true">◌</div><b>没有匹配的记录</b><span>换个筛选条件或清空搜索再试试</span>`
    : `<div class="empty-icon" aria-hidden="true">◌</div><b>暂无转发记录</b><span>有消息被转发或进入队列后会在这里出现</span>`;
}

function renderRecords() {
  const rows = state.records;
  setCount(els.tabRecordsCount, rows.length);
  if (els.recordTotalCount) els.recordTotalCount.textContent = rows.length ? `${rows.length} 条` : "";
  const groups = groupRecordsForDisplay(rows);
  const keys = groups.map((group) => group.key);
  if (!state.recordActiveKey || !keys.includes(state.recordActiveKey)) {
    state.recordActiveKey = keys.length ? keys[0] : null;
  }
  const signature = `${JSON.stringify(rows)}|${state.recordActiveKey}|${state.recordMergePools ? "merge" : "all"}`;
  if (signature === state.recordSignature) return; // 数据没变就不重建 DOM，避免媒体每 4 秒闪一下
  state.recordSignature = signature;
  els.recordEmpty.hidden = rows.length > 0;
  els.recordList.hidden = rows.length === 0;
  updateRecordsEmptyText();
  updateRecordsClearLabel();
  if (rows.length === 0) {
    els.recordList.innerHTML = "";
    els.recordDetail.innerHTML = recordDetailPlaceholder();
    observeRecordMedia(els.recordDetail);
    return;
  }
  const activeGroup = groups.find((group) => group.key === state.recordActiveKey) || groups[0];
  state.recordActiveKey = activeGroup.key;
  els.recordList.innerHTML = groups.map((group) => recordListItem(group, group.key === activeGroup.key)).join("");
  els.recordDetail.innerHTML = recordDetailCard(activeGroup);
  observeRecordMedia(els.recordDetail);
}

const MEDIA_KIND_LABEL = { image: "图片", video: "视频", record: "语音", file: "文件" };

function mediaKindLabel(kind) {
  return MEDIA_KIND_LABEL[kind] || "媒体";
}

function mediaPlaceholder(text) {
  const span = document.createElement("span");
  span.className = "media-placeholder";
  span.textContent = text;
  return span;
}

function renderRecordMedia(el, data) {
  const kind = (data && data.kind) || el.dataset.mediaKind || "file";
  const label = mediaKindLabel(kind);
  if (!data || data.ok === false) {
    if (data && data.too_large) {
      const size = data.size ? `（${(Number(data.size) / 1024 / 1024).toFixed(1)} MB）` : "";
      el.replaceChildren(mediaPlaceholder(`${label}过大${size}，无法预览`));
    } else if (data && data.unavailable) {
      el.replaceChildren(mediaPlaceholder(`${label}已不可用`));
    } else {
      el.replaceChildren(mediaPlaceholder(`${label}无法加载`));
    }
    el.classList.add("is-loaded");
    return;
  }
  const src = data.data_url || data.url || "";
  if (!src) {
    el.replaceChildren(mediaPlaceholder(`${label}不可用`));
    el.classList.add("is-loaded");
    return;
  }
  let node;
  if (kind === "image") {
    node = document.createElement("img");
    node.alt = "图片预览";
    node.loading = "lazy";
    node.title = "点击放大";
    node.classList.add("media-zoomable");
    node.addEventListener("click", () => openMediaModal(src, "image"));
  } else if (kind === "video") {
    node = document.createElement("video");
    node.controls = true;
    node.preload = "metadata";
    node.playsInline = true;
  } else if (kind === "record") {
    node = document.createElement("audio");
    node.controls = true;
    node.preload = "metadata";
  } else {
    node = null;
  }
  if (!node) {
    el.replaceChildren(mediaPlaceholder(data.name || label));
    el.classList.add("is-loaded");
    return;
  }
  node.src = src;
  node.addEventListener("error", () => {
    el.replaceChildren(mediaPlaceholder(`${label}无法加载`));
  }, { once: true });
  el.replaceChildren(node);
  el.classList.add("is-loaded");
}

function mediaRequestParams(el) {
  const index = el.dataset.mediaIndex || "";
  if (el.dataset.mediaRecord) return { record: el.dataset.mediaRecord, index };
  if (el.dataset.mediaPool) return { pool: el.dataset.mediaPool, uid: el.dataset.mediaUid || "", index };
  if (el.dataset.mediaQueue) return { queue: el.dataset.mediaQueue, uid: el.dataset.mediaUid || "", index };
  return { record: "0", index: "-1" };
}

function mediaCacheKey(el) {
  const index = el.dataset.mediaIndex || "";
  if (el.dataset.mediaRecord) return `r:${el.dataset.mediaRecord}:${index}`;
  if (el.dataset.mediaPool) return `p:${el.dataset.mediaPool}:${el.dataset.mediaUid || ""}:${index}`;
  if (el.dataset.mediaQueue) return `q:${el.dataset.mediaQueue}:${el.dataset.mediaUid || ""}:${index}`;
  return `x:${index}`;
}

async function loadRecordMedia(el) {
  if (el.classList.contains("is-loaded") || el.dataset.loading === "1") return;
  const cacheKey = mediaCacheKey(el);
  if (state.mediaCache.has(cacheKey)) {
    renderRecordMedia(el, state.mediaCache.get(cacheKey));
    return;
  }
  el.dataset.loading = "1";
  try {
    const data = await apiGet("panel/media", mediaRequestParams(el));
    state.mediaCache.set(cacheKey, data);
    renderRecordMedia(el, data);
  } catch (error) {
    el.replaceChildren(mediaPlaceholder(`${mediaKindLabel(el.dataset.mediaKind)}加载失败`));
    el.classList.add("is-loaded");
  } finally {
    el.dataset.loading = "";
  }
}

function observeRecordMedia(root = els.recordList) {
  if (!root) return;
  const previous = state.mediaObservers.get(root);
  if (previous) {
    previous.disconnect();
    state.mediaObservers.delete(root);
  }
  const items = Array.from(root.querySelectorAll(".record-media-item:not(.is-loaded):not(.media-video-trigger)"));
  if (items.length === 0) return;
  const pending = [];
  for (const el of items) {
    const cacheKey = mediaCacheKey(el);
    if (state.mediaCache.has(cacheKey)) {
      renderRecordMedia(el, state.mediaCache.get(cacheKey));
    } else {
      pending.push(el);
    }
  }
  if (pending.length === 0) return;
  if (typeof IntersectionObserver === "undefined") {
    for (const el of pending) loadRecordMedia(el);
    return;
  }
  const observer = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      observer.unobserve(entry.target);
      loadRecordMedia(entry.target);
    }
  }, { rootMargin: "160px" });
  state.mediaObservers.set(root, observer);
  for (const el of pending) observer.observe(el);
}

/* ---- 渲染：规则 ---- */

function ruleTagList(rule) {
  const tags = [];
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
    if (rule.digest_unpooled_interval > 0 && !rule.digest_also_send) {
      tags.push(badge(`未进池间隔 ${rule.digest_unpooled_interval}s`, "info"));
    }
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

function mediaItemHtml(attrs, item) {
  const attrText = Object.entries(attrs)
    .map(([key, value]) => `data-media-${escapeHtml(key)}="${escapeHtml(value)}"`)
    .join(" ");
  const kind = item.kind || "file";
  const common = `${attrText} data-media-index="${escapeHtml(item.index)}" data-media-kind="${escapeHtml(kind)}"`;
  if (kind === "video") {
    return `<button type="button" class="record-media-item media-video-trigger" ${common} title="点击播放视频">
      <span class="media-play" aria-hidden="true">▶</span><span>点击播放视频</span>
    </button>`;
  }
  return `<div class="record-media-item" ${common}>${mediaPlaceholder(mediaKindLabel(kind))}</div>`;
}

function mediaItemsHtml(items, attrs) {
  const list = Array.isArray(items) ? items : [];
  if (list.length === 0) return "";
  return `<div class="record-media">${list.map((item) => mediaItemHtml(attrs, item)).join("")}</div>`;
}

function queueItemRow(entry) {
  const tags = [];
  if (entry.due_in > 0) tags.push(badge(`约 ${entry.due_in} 秒后`, "info"));
  if (entry.native) tags.push(badge("待原生转发", "info"));
  const mediaHtml = mediaItemsHtml(entry.media, {
    queue: entry.rule_key || "",
    uid: entry.uid || "",
  });
  return `
    <li class="queue-item chat-row outgoing" draggable="true" data-drag-id="${escapeHtml(entry.uid || "")}">
      <span class="chat-avatar outgoing" aria-hidden="true">${SEND_ICON_SVG}</span>
      <div class="chat-body">
        <div class="chat-meta">
          ${tags.join("")}
          <button class="item-delete-btn" type="button" data-act="queue-item-delete"
            data-uid="${escapeHtml(entry.uid || "")}" title="删除" aria-label="删除">${DELETE_ICON_SVG}</button>
        </div>
        <div class="chat-bubble">
          <div class="chat-target"><span class="route-side-label">发往</span>${umoStack([entry.target])}</div>
          ${collapsibleTextHtml(entry.summary || "（无摘要）", "chat-text", `q:${entry.uid || ""}`)}
          ${mediaHtml}
        </div>
      </div>
    </li>`;
}

function renderQueue() {
  const queue = state.queue;
  if (!queue) return;
  // 全局队列配置直接渲染成可改控件；运行状态（是否在发 / 积压）仍用只读卡片
  const statusCards = [
    {
      label: "发送状态",
      value: queue.paused ? "已暂停" : (queue.enabled === false ? "已停用" : "正常发送"),
      action: "queue-pause",
      actionHint: queue.paused ? "点击恢复队列发送" : "点击暂停队列发送",
      tone: (queue.paused || queue.enabled === false) ? "warn" : "ok",
    },
    {
      label: "当前积压",
      value: `${queue.pending} 条`,
      tone: queue.pending > 0 ? "warn" : "",
    },
  ];
  if (!inlineEditingActive(els.queueStatus)) {
    els.queueStatus.innerHTML = inlineSettingsHtml(queue.settings, [], "队列设置", "queue", state.queueAdvancedOpen)
      + `<div class="status-strip">${statusCards.map(statCard).join("")}</div>`;
  }
  const entries = queue.entries || [];
  els.queueEmpty.hidden = entries.length > 0;
  els.queueEntries.hidden = entries.length === 0;
  if (entries.length === 0) {
    els.queueEntries.innerHTML = "";
    observeRecordMedia(els.queueEntries);
    return;
  }
  const groups = groupQueueEntries(entries);
  const activeKey = pickActiveKey(groups.map((group) => group.key), state.queueActiveKey);
  state.queueActiveKey = activeKey;
  const activeGroup = groups.find((group) => group.key === activeKey) || groups[0];
  const targetsOf = (group) => Array.from(new Set((group.items || []).map((item) => item.target).filter(Boolean)));
  const intervalOf = (group) => {
    const found = (group.items || []).find((item) => Number(item.interval) > 0);
    return found ? Number(found.interval) : 0;
  };
  const groupInfo = (group) => {
    const targets = targetsOf(group);
    if (targets.length === 1) {
      return {
        avatarUmo: targets[0],
        name: umoDisplayName(targets[0]) || group.rule_name || "未命名规则",
        sub: `${group.rule_label || ""} ${group.rule_name || ""}`.trim(),
      };
    }
    return {
      avatarUmo: targets[0] || "",
      name: group.rule_name || "未命名规则",
      sub: `${targets.length || "多"} 个目标`,
    };
  };
  const groupTooltip = (group) => [
    `规则 ${group.rule_label || ""} ${group.rule_name || ""}`.trim(),
    ...targetsOf(group).map((umo) => `目标：${umoDisplayName(umo)}（${umo}）`),
  ].join("\n");
  const contactRows = groups.map((group) => {
    const info = groupInfo(group);
    return contactRowHtml(
      group.key,
      group.key === activeKey,
      chatAvatarText(info.avatarUmo),
      info.name,
      "",
      `${group.items.length} 条`,
      groupTooltip(group),
    );
  }).join("");
  const activeInfo = groupInfo(activeGroup);
  const activeInterval = intervalOf(activeGroup);
  const scrollSnapshot = captureChatScroll(els.queueEntries);
  els.queueEntries.innerHTML = `
    <div class="chat-shell">
      <aside class="chat-contacts">
        <div class="chat-contacts-head">
          <span>联系人</span>
          <span class="chat-contacts-count">${groups.length}</span>
        </div>
        <ul class="chat-contact-list">${contactRows}</ul>
      </aside>
      <section class="chat-conversation" data-rule-key="${escapeHtml(activeGroup.key)}">
        <header class="chat-conv-head">
          <span class="chat-conv-avatar" aria-hidden="true">${escapeHtml(chatAvatarText(activeInfo.avatarUmo))}</span>
          <div class="chat-conv-title">
            <span class="chat-conv-name">${escapeHtml(activeInfo.name)}</span>
            <span class="chat-conv-sub">
              <span class="record-msg-rule">
                <span class="rule-id">${escapeHtml(activeGroup.rule_label || "?")}</span>
                <span>${escapeHtml(activeGroup.rule_name || "未命名规则")}</span>
              </span>
              ${activeInterval > 0 ? badge(`间隔 ${activeInterval}s`, "warn") : ""}
            </span>
          </div>
          <div class="chat-conv-actions">
            <button class="small" type="button" data-act="queue-send-one"
              data-rule-key="${escapeHtml(activeGroup.key)}"
              title="立即发送队列中的第一条消息（每点一次发一条）">发送</button>
          </div>
        </header>
        <ul class="item-list drag-list chat-list">
          ${activeGroup.items.map(queueItemRow).join("")}
        </ul>
        <div class="chat-conv-foot">
          <span>${activeGroup.items.length} 条待发 · 按住整条消息拖动排序</span>
          <div class="chat-conv-actions">
            <button class="small ghost danger" type="button" data-act="queue-clear"
              ${queue.pending > 0 ? "" : "disabled"} title="清空全部待发消息">清空</button>
            <button class="small" type="button" data-act="queue-flush"
              ${queue.pending > 0 ? "" : "disabled"} title="绕过间隔发送全部待发消息">全部发送</button>
          </div>
        </div>
      </section>
    </div>`;
  restoreChatScroll(els.queueEntries, scrollSnapshot);
  observeRecordMedia(els.queueEntries);
}

/* ---- 渲染：定时汇总 ---- */

function poolItemRow(pool, item) {
  const mediaHtml = mediaItemsHtml(item.media, {
    pool: pool.key || "",
    uid: item.uid || "",
  });
  const avatarSeed = item.sender_name || String(item.source_umo || "").split(":")[0] || "";
  return `
    <li class="pool-item chat-row incoming" draggable="true" data-drag-id="${escapeHtml(item.uid || "")}">
      <span class="chat-avatar incoming" aria-hidden="true">${escapeHtml(avatarInitial(avatarSeed))}</span>
      <div class="chat-body">
        <div class="chat-meta">
          <span class="chat-sender">${escapeHtml(item.sender_name || "未知发送者")}</span>
          <span class="record-time">${escapeHtml(formatTs(item.ts))}</span>
          <button class="item-delete-btn" type="button" data-act="digest-item-delete"
            data-pool="${escapeHtml(pool.key)}" data-uid="${escapeHtml(item.uid || "")}"
            title="删除" aria-label="删除">${DELETE_ICON_SVG}</button>
        </div>
        <div class="chat-bubble">
          <div class="chat-target"><span class="route-side-label">来自</span>${umoStack([item.source_umo])}</div>
          ${collapsibleTextHtml(item.summary || "（无摘要）", "chat-text", `d:${pool.key || ""}:${item.uid || ""}`)}
          ${mediaHtml}
        </div>
      </div>
    </li>`;
}

function renderDigest() {
  const digest = state.digest;
  if (!digest) return;
  // 全局汇总配置直接渲染成可改控件；待发情况仍用只读卡片
  const statusCards = [
    {
      label: "汇总状态",
      value: digest.paused ? "已暂停" : (digest.enabled === false ? "已停用" : "正常汇总"),
      action: "digest-pause",
      actionHint: digest.paused ? "点击恢复定时汇总" : "点击暂停定时汇总",
      tone: (digest.paused || digest.enabled === false) ? "warn" : "ok",
    },
    {
      label: "待发消息",
      value: `${digest.pending} 条`,
      tone: digest.pending > 0 ? "warn" : "",
    },
  ];
  if (!inlineEditingActive(els.digestStatus)) {
    els.digestStatus.innerHTML = inlineSettingsHtml(digest.settings, [], "汇总设置", "digest", state.digestAdvancedOpen)
      + `<div class="status-strip">${statusCards.map(statCard).join("")}</div>`;
  }
  const pools = digest.pools || [];
  els.digestEmpty.hidden = pools.length > 0;
  els.digestPools.hidden = pools.length === 0;
  if (pools.length === 0) {
    els.digestPools.innerHTML = "";
    observeRecordMedia(els.digestPools);
    return;
  }
  const activeKey = pickActiveKey(pools.map((pool) => pool.key), state.digestActiveKey);
  state.digestActiveKey = activeKey;
  const activePool = pools.find((pool) => pool.key === activeKey) || pools[0];
  const titleOf = (pool) => pool.rule_name || "未命名规则";
  const targetNameOf = (pool) => umoDisplayName(pool.target) || titleOf(pool);
  const poolTooltip = (pool) => [
    `规则 ${pool.rule_label || ""} ${titleOf(pool)}`.trim(),
    ...(pool.sources || []).map((umo) => `来源：${umoDisplayName(umo)}（${umo}）`),
    `目标：${targetNameOf(pool)}（${pool.target || ""}）`,
  ].join("\n");
  const contactRows = pools.map((pool) => {
    const itemCount = (pool.items || []).length;
    return contactRowHtml(
      pool.key,
      pool.key === activeKey,
      chatAvatarText(pool.target),
      targetNameOf(pool),
      "",
      `${itemCount} 条`,
      poolTooltip(pool),
    );
  }).join("");
  const activeTitle = titleOf(activePool);
  const activeItems = activePool.items || [];
  const sourceNames = Array.from(new Set(
    (activePool.sources || []).map((umo) => umoDisplayName(umo)).filter(Boolean),
  ));
  const routeText = `来源 ${sourceNames.join("、") || "—"} → 目标 ${targetNameOf(activePool)}`;
  const routeTitle = [
    ...(activePool.sources || []).map((umo) => `来源：${umoDisplayName(umo)}（${umo}）`),
    `目标：${targetNameOf(activePool)}（${activePool.target || ""}）`,
  ].join("\n");
  const schedule = activePool.daily_at ? `每天 ${activePool.daily_at}` : `每 ${activePool.interval_minutes} 分钟`;
  const tags = [
    badge(schedule),
    badge(formatCountdown(activePool.due_at), "warn"),
    badge(`攒 ${activePool.count} 条`, "info"),
  ];
  if (activePool.also_send) tags.push(badge("同时照常转发"));
  if (activePool.preserve_forward) tags.push(badge("聊天记录单独发"));
  const itemsHtml = activeItems.length
    ? `<ul class="item-list drag-list chat-list" data-pool-key="${escapeHtml(activePool.key)}">
         ${activeItems.map((item) => poolItemRow(activePool, item)).join("")}
       </ul>`
    : `<div class="chat-conv-empty">这个汇总池暂时没有消息</div>`;
  const scrollSnapshot = captureChatScroll(els.digestPools);
  els.digestPools.innerHTML = `
    <div class="chat-shell">
      <aside class="chat-contacts">
        <div class="chat-contacts-head">
          <span>联系人</span>
          <span class="chat-contacts-count">${pools.length}</span>
        </div>
        <ul class="chat-contact-list">${contactRows}</ul>
      </aside>
      <section class="chat-conversation">
        <header class="chat-conv-head">
          <span class="chat-conv-avatar" aria-hidden="true">${escapeHtml(chatAvatarText(activePool.target))}</span>
          <div class="chat-conv-title">
            <span class="chat-conv-name">${escapeHtml(targetNameOf(activePool))}</span>
            <span class="chat-conv-sub">
              <span class="record-msg-rule">
                <span class="rule-id">${escapeHtml(activePool.rule_label || "?")}</span>
                <span>${escapeHtml(activeTitle)}</span>
              </span>
              <span class="chat-route-line" title="${escapeHtml(routeTitle)}">${escapeHtml(routeText)}</span>
            </span>
          </div>
          <div class="chat-conv-actions">
            <button class="small" type="button" data-act="digest-flush-pool" data-pool="${escapeHtml(activePool.key)}">立即发送</button>
          </div>
        </header>
        <div class="chat-conv-meta">
          <div class="tag-row">${tags.join("")}</div>
        </div>
        ${itemsHtml}
        <div class="chat-conv-foot">
          <span>${activeItems.length ? `共 ${activeItems.length} 条 · 按住整条消息拖动排序` : ""}</span>
          <div class="chat-conv-actions">
            <button class="small ghost danger" type="button" data-act="digest-clear"
              ${digest.pending > 0 ? "" : "disabled"} title="清空全部汇总池">清空</button>
            <button class="small" type="button" data-act="digest-flush"
              ${digest.pending > 0 ? "" : "disabled"} title="立即发送全部汇总池">全部发送</button>
          </div>
        </div>
      </section>
    </div>`;
  restoreChatScroll(els.digestPools, scrollSnapshot);
  observeRecordMedia(els.digestPools);
}

/* ---- 渲染：节点图 ---- */

const GRAPH_SOURCE_X = 28;
const GRAPH_RULE_X = 420;
const GRAPH_TOP = 24;
// 同一个目标的规则竖着紧贴排（只留一条细缝），不同目标之间空得明显一点
const GRAPH_RULE_STACK_GAP = 8;
const GRAPH_CLUSTER_GAP = 34;
const GRAPH_GROUP_GAP = 48;
const GRAPH_MIN_SCALE = 0.12;
const GRAPH_FIT_MAX_SCALE = 1.35;
const GRAPH_MAX_SCALE = 2.4;
const GRAPH_WHEEL_ZOOM_SPEED = 0.0015;

function graphGroupKey(rule) {
  const sources = (rule.sources || []).map((umo) => String(umo || "").trim()).filter(Boolean);
  return sources.slice().sort().join("\n") || "__none__";
}

function graphTargetKey(rule) {
  const targets = (rule.targets || []).map((umo) => String(umo || "").trim()).filter(Boolean);
  return targets.slice().sort().join("\n") || "__none__";
}

function graphLayoutRules(rules) {
  // 只把「同目标的规则」往一起挪：目标独有的规则保持原有先后，
  // 共用目标的几条规则紧跟在该簇第一条的位置，避免整组顺序被重排
  const byKey = new Map();
  for (const rule of rules) {
    const key = graphTargetKey(rule);
    const list = byKey.get(key) || [];
    list.push(rule);
    byKey.set(key, list);
  }
  const emitted = new Set();
  const ordered = [];
  for (const rule of rules) {
    const key = graphTargetKey(rule);
    const cluster = byKey.get(key) || [];
    if (cluster.length < 2) {
      ordered.push(rule);
      continue;
    }
    if (emitted.has(key)) continue;
    emitted.add(key);
    ordered.push(...cluster);
  }
  return ordered;
}

function graphLayoutClusters(rules) {
  // 画布上的竖向分组：同目标的规则合成一簇竖着紧贴，簇与簇之间空开
  const byKey = new Map();
  const ordered = [];
  for (const rule of graphLayoutRules(rules)) {
    const key = graphTargetKey(rule);
    let cluster = byKey.get(key);
    if (!cluster) {
      cluster = { key, rules: [] };
      byKey.set(key, cluster);
      ordered.push(cluster);
    }
    cluster.rules.push(rule);
  }
  return ordered;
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
  // 首帧估算位置：真实高度要等节点渲染完才知道，渲染后会由 applyGraphStackLayout 精排
  const positions = {};
  let y = GRAPH_TOP;
  for (const group of groups) {
    const clusters = graphLayoutClusters(group.rules);
    const estimatedRule = 150;
    let cursor = 0;
    for (const cluster of clusters) {
      cluster.rules.forEach((rule) => {
        positions[`rule:${rule.id}`] = { x: GRAPH_RULE_X, y: y + cursor };
        cursor += estimatedRule + GRAPH_RULE_STACK_GAP;
      });
      cursor += GRAPH_CLUSTER_GAP;
    }
    const blockHeight = Math.max(cursor - GRAPH_CLUSTER_GAP, 150);
    positions[`group:${group.key}`] = {
      x: GRAPH_SOURCE_X,
      y: y + Math.max(0, (blockHeight - 90) / 2),
    };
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

function applyGraphStackLayout(groups) {
  // 节点渲染完才知道真实高度：这里按实测高度把同目标的规则竖着紧贴排好，
  // 手动拖过的节点保持用户位置，不参与自动堆叠
  const nodeOf = (ruleId) => els.graphNodes.querySelector(`.gnode-rule[data-rule-id="${ruleId}"]`);
  const dragged = state.graphDragged;
  let y = GRAPH_TOP;
  for (const group of groups) {
    const clusters = graphLayoutClusters(group.rules);
    const groupTop = y;
    for (const cluster of clusters) {
      for (const rule of cluster.rules) {
        const node = nodeOf(rule.id);
        if (!node) continue;
        const height = node.offsetHeight || 150;
        if (!dragged.has(`rule:${rule.id}`)) {
          node.style.left = `${GRAPH_RULE_X}px`;
          node.style.top = `${y}px`;
          state.graphPositions[`rule:${rule.id}`] = { x: GRAPH_RULE_X, y };
        }
        y += height + GRAPH_RULE_STACK_GAP;
      }
      // 簇内最后一颗后面不按细缝算，换成簇间距
      y += GRAPH_CLUSTER_GAP - GRAPH_RULE_STACK_GAP;
    }
    const blockHeight = Math.max(y - GRAPH_CLUSTER_GAP - groupTop, 150);
    const sourceNode = els.graphNodes.querySelector(`.gnode-source[data-group-id="${group.id}"]`);
    if (sourceNode && !dragged.has(`group:${group.key}`)) {
      const sourceY = groupTop + Math.max(0, (blockHeight - (sourceNode.offsetHeight || 90)) / 2);
      sourceNode.style.top = `${sourceY}px`;
      state.graphPositions[`group:${group.key}`] = { x: GRAPH_SOURCE_X, y: sourceY };
    }
    y = groupTop + blockHeight + GRAPH_GROUP_GAP;
  }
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
        <span class="gnode-count">${group.rules.length} 条规则</span>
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
    state.graphContentWidth = 0;
    state.graphContentHeight = 0;
    state.graphView = { scale: 1, tx: 0, ty: 0 };
    state.graphViewTouched = false;
    state.graphFitPending = false;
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
  // 节点真实高度到手后再精排：同目标的规则竖着紧贴成一组
  applyGraphStackLayout(groups);
  let maxRight = 0;
  let maxBottom = 0;
  for (const el of els.graphNodes.querySelectorAll(".gnode")) {
    maxRight = Math.max(maxRight, el.offsetLeft + el.offsetWidth);
    maxBottom = Math.max(maxBottom, el.offsetTop + el.offsetHeight);
  }
  const width = Math.max(maxRight + 24, 360);
  const height = Math.max(maxBottom + 24, 320);
  els.graphNodes.style.width = `${width}px`;
  els.graphNodes.style.height = `${height}px`;
  els.graphViewport.style.width = `${width}px`;
  els.graphViewport.style.height = `${height}px`;
  els.graphEdges.style.width = `${width}px`;
  els.graphEdges.style.height = `${height}px`;
  els.graphEdges.setAttribute("viewBox", `0 0 ${width} ${height}`);
  state.graphContentWidth = width;
  state.graphContentHeight = height;
  drawGraphEdges();
  applyGraphView();
  if (!state.graphViewTouched) {
    if (els.graphCanvas.clientWidth > 0) fitGraphView();
    else state.graphFitPending = true;
  }
  if (state.graphSelected && !els.graphEditor.hidden) {
    positionGraphEditor(selectedGraphNode());
  }
}

function applyGraphView() {
  const view = state.graphView;
  const tx = Math.round(view.tx);
  const ty = Math.round(view.ty);
  const scale = Math.round(view.scale * 10000) / 10000;
  if (els.graphViewport) {
    // 位移取整、缩放保留 4 位小数，避免亚像素平移让文字发虚
    els.graphViewport.style.transform =
      `translate(${tx}px, ${ty}px) scale(${scale})`;
  }
  if (els.graphCanvas) {
    els.graphCanvas.style.backgroundSize =
      `${22 * scale}px ${22 * scale}px`;
    els.graphCanvas.style.backgroundPosition = `${tx}px ${ty}px`;
  }
  if (els.graphZoomLabel) {
    els.graphZoomLabel.textContent = `${Math.round(view.scale * 100)}%`;
  }
  if (state.graphSelected && els.graphEditor && !els.graphEditor.hidden) {
    positionGraphEditor(selectedGraphNode());
  }
}

function fitGraphView() {
  const canvas = els.graphCanvas;
  const width = state.graphContentWidth || 0;
  const height = state.graphContentHeight || 0;
  if (!canvas || width <= 0 || height <= 0 || canvas.clientWidth <= 0 || canvas.clientHeight <= 0) {
    state.graphFitPending = true;
    return;
  }
  const pad = 12;
  const availW = Math.max(80, canvas.clientWidth - pad * 2);
  const availH = Math.max(80, canvas.clientHeight - pad * 2);
  const scale = Math.min(
    GRAPH_FIT_MAX_SCALE,
    Math.max(GRAPH_MIN_SCALE, Math.min(availW / width, availH / height)),
  );
  const freeX = Math.max(0, canvas.clientWidth - width * scale);
  const freeY = Math.max(0, canvas.clientHeight - height * scale);
  const view = state.graphView;
  view.scale = scale;
  // 居中最多只留 16px 额外边距，避免内容缩完后四周空出一大片
  view.tx = pad + Math.min(16, freeX / 2);
  view.ty = pad + Math.min(16, freeY / 2);
  state.graphViewTouched = false;
  state.graphFitPending = false;
  applyGraphView();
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

function renderGraphEnabledButton(enabled) {
  if (!els.graphEnabled) return;
  els.graphEnabled.textContent = enabled ? "已启用" : "已停用";
  els.graphEnabled.classList.toggle("is-on", enabled);
  els.graphEnabled.dataset.enabled = enabled ? "1" : "0";
  els.graphEnabled.title = enabled ? "点击停用规则" : "点击启用规则";
}

function updateGraphInheritFields() {
  if (els.graphContentTypes && els.graphContentInherit) {
    els.graphContentTypes.hidden = els.graphContentInherit.checked;
  }
  if (els.graphFilterPatternsField && els.graphFilterMode) {
    els.graphFilterPatternsField.hidden = ["inherit", "off"].includes(els.graphFilterMode.value);
  }
  if (els.graphSenderFilterListField && els.graphSenderFilterMode) {
    els.graphSenderFilterListField.hidden = ["inherit", "off"].includes(els.graphSenderFilterMode.value);
  }
  if (els.graphProxyField && els.graphUseProxy) {
    els.graphProxyField.hidden = !els.graphUseProxy.checked;
  }
}

function setGraphEditMode(mode) {
  state.graphEditMode = mode;
  for (const chip of els.graphModeChips.querySelectorAll(".chip[data-mode]")) {
    chip.classList.toggle("on", chip.dataset.mode === mode);
  }
  els.graphCooldownField.hidden = mode !== "direct";
  els.graphQueueField.hidden = mode !== "queue";
  els.graphDigestField.hidden = mode !== "digest";
  els.graphDailyField.hidden = mode !== "digest";
  els.graphQueueMaxField.hidden = mode !== "queue";
  els.graphAlsoField.hidden = mode !== "digest";
  els.graphDigestPreserveField.hidden = mode !== "digest";
  els.graphDigestContentField.hidden = mode !== "digest";
  updateGraphDigestUnpooledVisibility();
  updateGraphCooldownHint();
}

function updateGraphDigestUnpooledVisibility() {
  if (!els.graphDigestUnpooledField) return;
  // 开了「汇总同时照常转发」时未进池内容仍走普通流程、不受这条间隔影响，填了也不生效
  const also = Boolean(els.graphDigestAlso && els.graphDigestAlso.checked);
  const hide = state.graphEditMode !== "digest" || also;
  els.graphDigestUnpooledField.hidden = hide;
  if (els.graphDigestUnpooled) els.graphDigestUnpooled.disabled = hide;
}

function updateGraphCooldownHint() {
  if (!els.graphCooldownHint || !els.graphCooldown) return;
  const globalCd = Number(state.defaultCooldown || 0);
  els.graphCooldownHint.textContent = globalCd > 0
    ? `全局默认 ${globalCd} 秒；留空继承，0=关闭`
    : "全局默认关闭；留空继承，0=关闭";
  els.graphCooldown.placeholder = globalCd > 0
    ? `留空继承全局（${globalCd} 秒）`
    : "留空继承全局（当前关闭）";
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

async function moveSelectedRuleTo(target) {
  if (!state.graphSelected || state.graphSelected.type !== "rule") return;
  const total = state.rules.length;
  if (!Number.isInteger(target) || target < 1 || target > total) {
    toast(`编号需为 1–${total} 的整数`, true);
    return;
  }
  const current = state.graphSelected.id;
  if (target === current) return;
  const order = state.rules.map((rule) => rule.id);
  const [moved] = order.splice(current - 1, 1);
  order.splice(target - 1, 0, moved);
  await performAction("rule_reorder", { order });
  state.graphSelected = { type: "rule", id: target };
  updateGraphSelectionClasses();
  renderGraphEditor();
  syncRuleMoveModal();
}

function syncRuleMoveModal() {
  if (!els.ruleMoveModal || els.ruleMoveModal.hidden) return;
  if (!state.graphSelected || state.graphSelected.type !== "rule") {
    closeRuleMoveModal();
    return;
  }
  const current = state.graphSelected.id;
  const total = state.rules.length;
  els.ruleMoveTitle.textContent = `移动规则 #${current}`;
  els.ruleMoveDesc.textContent = `第 ${current} / 共 ${total} 条`;
  els.ruleMoveInput.min = "1";
  els.ruleMoveInput.max = String(total);
  els.ruleMoveInput.value = String(current);
  els.ruleMoveUp.disabled = current <= 1;
  els.ruleMoveDown.disabled = current >= total;
}

function openRuleMoveModal() {
  if (!state.graphSelected || state.graphSelected.type !== "rule") return;
  els.ruleMoveModal.hidden = false;
  syncRuleMoveModal();
  setTimeout(() => {
    els.ruleMoveInput.focus();
    els.ruleMoveInput.select();
  }, 30);
}

function closeRuleMoveModal() {
  if (!els.ruleMoveModal) return;
  els.ruleMoveModal.hidden = true;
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
  syncRuleMoveModal();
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
    els.graphSourceHint.textContent = `${group.rules.length} 条规则 · 拖动排序`;
    // 列表按全局规则编号顺序（拖动排序写回的是全局顺序，不能按画布聚拢后的顺序排）
    els.graphSourceRules.innerHTML = group.rules.map((rule) => `
      <li class="source-rule" data-drag-id="${rule.id}">
        <span class="drag-handle" draggable="true" title="拖动调整规则顺序" aria-label="拖动调整规则顺序">⋮⋮</span>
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
  const titleText = rule.remark || rule.name || "规则";
  els.graphRuleTitle.textContent = titleText;
  els.graphRuleTitle.dataset.initial = titleText;
  if (els.graphRuleInfo) els.graphRuleInfo.innerHTML = ruleTagList(rule);
  renderGraphEnabledButton(Boolean(rule.enabled));
  els.graphHideHeader.checked = Boolean(rule.hide_header);
  els.graphSources.value = (rule.sources || []).join("\n");
  els.graphTargets.value = (rule.targets || []).join("\n");
  els.graphCooldown.value = rule.cooldown_custom ? String(rule.cooldown ?? 0) : "";
  els.graphFilterMode.value = rule.filter_mode || "inherit";
  els.graphFilterPatterns.value = (rule.filter_patterns || []).join("\n");
  els.graphSenderFilterMode.value = rule.sender_filter_mode || "inherit";
  els.graphSenderFilterList.value = (rule.sender_filter_list || []).join("\n");
  els.graphQueueMax.value = String(rule.queue_max ?? 0);
  els.graphDownloadMedia.value = rule.download_media_raw || "inherit";
  els.graphAtLookup.value = rule.at_lookup_raw || "inherit";
  els.graphUseProxy.checked = Boolean(rule.use_proxy);
  els.graphProxyUrl.value = rule.proxy_url || "";
  els.graphProxyUrl.disabled = !els.graphUseProxy.checked;
  els.graphDigestPreserve.value = rule.digest_preserve_forward_raw || "inherit";
  const digestChosen = new Set(rule.digest_content_types_keys || []);
  els.graphDigestContentTypes.innerHTML = (state.contentCatalog || []).map((ct) => `
    <button type="button" class="chip${digestChosen.has(ct.key) ? " on" : ""}" data-dct="${escapeHtml(ct.key)}">
      ${escapeHtml(ct.label)}
    </button>`).join("");
  const inherited = !rule.content_types_custom;
  els.graphContentInherit.checked = inherited;
  els.graphContentTypes.classList.toggle("is-disabled", inherited);
  const chosen = new Set(rule.content_types_keys || []);
  const globalChosen = new Set(state.defaultContentTypes || []);
  els.graphContentTypes.innerHTML = (state.contentCatalog || []).map((ct) => {
    const selected = chosen.has(ct.key);
    const outsideGlobal = !globalChosen.has(ct.key);
    const cls = `chip${selected ? " on" : ""}${!selected && outsideGlobal ? " is-global-off" : ""}${selected && outsideGlobal ? " is-custom-on" : ""}`;
    const title = outsideGlobal
      ? (selected
        ? `${ct.label}（规则已选中，不在全局默认内容类型中）`
        : `${ct.label}（不在全局默认内容类型中）`)
      : ct.label;
    return `<button type="button" class="${cls}" data-ct="${escapeHtml(ct.key)}" title="${escapeHtml(title)}">
      ${escapeHtml(ct.label)}
    </button>`;
  }).join("");
  els.graphQueueInterval.value = String(rule.queue_interval > 0 ? rule.queue_interval : 60);
  els.graphDigestMinutes.value = String(rule.digest_minutes > 0 ? rule.digest_minutes : 60);
  els.graphDigestDaily.value = rule.digest_daily_at || "";
  els.graphDigestAlso.checked = Boolean(rule.digest_also_send);
  els.graphDigestUnpooled.value = String(rule.digest_unpooled_interval || 0);
  setGraphEditMode(rule.forward_mode || "direct");
  updateGraphInheritFields();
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
    // 拖过的节点从此按用户摆放处理，不再被自动堆叠覆盖
    state.graphDragged.add(positionKey);
    state.graphViewTouched = true;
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
        // 刷新后规则已换了来源：编辑面板里的来源文本框跟着重绘，否则接着点保存
        // 会把改动前的旧来源原样提交回去（又把来源改回旧值）
        if (state.graphSelected && state.graphSelected.type === "rule"
          && state.graphSelected.id === ruleId) {
          renderGraphEditor();
        }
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

function applyPanelMode(mode) {
  state.panelMode = mode === "complex" ? "complex" : "simple";
  document.body.dataset.panelMode = state.panelMode;
  if (els.panelModeSwitch) {
    for (const button of els.panelModeSwitch.querySelectorAll("button[data-mode]")) {
      button.classList.toggle("on", button.dataset.mode === state.panelMode);
    }
  }
}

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
  if (tab === "settings") loadSettings();
  if (tab === "graph") {
    renderGraph();
    if (state.graphFitPending && !state.graphViewTouched) fitGraphView();
    renderGraphEditor();
  }
}

async function handleDigestClick(event) {
  const contact = event.target.closest ? event.target.closest("[data-chat-contact]") : null;
  if (contact) {
    const key = contact.dataset.chatContact || "";
    if (key && key !== state.digestActiveKey) {
      state.digestActiveKey = key;
      renderDigest();
    }
    return;
  }
  const flush = event.target.closest("button[data-act='digest-flush-pool']");
  if (flush) {
    await performAction("digest_flush_pool", { key: flush.dataset.pool });
    return;
  }
  const flushAll = event.target.closest("button[data-act='digest-flush']");
  if (flushAll) {
    const pending = state.digest ? state.digest.pending : 0;
    const ok = await confirmAction(
      "立即发送全部汇总池？",
      `将把各汇总池攒下的 ${pending} 条消息立刻发出，不等周期到点。`,
      "全部发送",
    );
    if (!ok) return;
    await performAction("digest_flush");
    return;
  }
  const clearAll = event.target.closest("button[data-act='digest-clear']");
  if (clearAll) {
    const pending = state.digest ? state.digest.pending : 0;
    const ok = await confirmAction(
      "清空汇总池？",
      `将丢弃攒下还没发的 ${pending} 条消息（不能撤销）。`,
      "清空",
    );
    if (!ok) return;
    await performAction("digest_clear");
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
  const contact = event.target.closest ? event.target.closest("[data-chat-contact]") : null;
  if (contact) {
    const key = contact.dataset.chatContact || "";
    if (key && key !== state.queueActiveKey) {
      state.queueActiveKey = key;
      renderQueue();
    }
    return;
  }
  const sendOne = event.target.closest("button[data-act='queue-send-one']");
  if (sendOne) {
    await performAction("queue_send_one", { rule_key: sendOne.dataset.ruleKey || "" });
    return;
  }
  const flushAll = event.target.closest("button[data-act='queue-flush']");
  if (flushAll) {
    const pending = state.queue ? state.queue.pending : 0;
    const ok = await confirmAction(
      "立即发送全部待发消息？",
      `将绕过队列间隔，把当前积压的 ${pending} 条消息一次发出。`,
      "全部发送",
    );
    if (!ok) return;
    await performAction("queue_flush");
    return;
  }
  const clearAll = event.target.closest("button[data-act='queue-clear']");
  if (clearAll) {
    const pending = state.queue ? state.queue.pending : 0;
    const ok = await confirmAction(
      "清空发送队列？",
      `将丢弃当前积压的 ${pending} 条消息并清理它们的媒体缓存（不影响定时汇总池）。`,
      "清空",
    );
    if (!ok) return;
    await performAction("queue_clear");
    return;
  }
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
  const { item, group, onReorder, onCancel, wholeItem = false } = options;
  let dragging = null;
  let draggingGroup = null;
  let dropped = false;

  container.addEventListener("dragstart", (event) => {
    let itemEl = null;
    if (wholeItem) {
      if (event.target.closest && event.target.closest("button, input, textarea, select, a")) {
        event.preventDefault();
        return;
      }
      itemEl = event.target.closest ? event.target.closest(item) : null;
    } else {
      const handle = event.target.closest ? event.target.closest(".drag-handle") : null;
      if (!handle) return;
      itemEl = handle.closest(item);
    }
    if (!itemEl) return;
    dragging = itemEl;
    draggingGroup = group ? itemEl.closest(group) : container;
    dropped = false;
    state.dragActive = true;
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
    if (target) {
      if (!scope.contains(target)) return;
      if (group && target.closest(group) !== scope) return;
    } else if (!scope.contains(event.target)) {
      return;
    }
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
    if (!target || target === dragging) return;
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
    state.dragActive = false;
    if (order.length && typeof onReorder === "function") onReorder(order, groupEl);
    void dragged;
  });

  container.addEventListener("dragend", () => {
    if (!dragging) return;
    dragging.classList.remove("is-dragging");
    dragging = null;
    draggingGroup = null;
    state.dragActive = false;
    if (!dropped && typeof onCancel === "function") onCancel();
  });
}

function openMediaModal(src, kind = "video") {
  if (!els.mediaModal || !els.mediaModalBody) return;
  els.mediaModalBody.replaceChildren();
  if (kind === "video" || kind === "record") {
    const node = document.createElement(kind === "video" ? "video" : "audio");
    node.src = src;
    node.controls = true;
    node.autoplay = true;
    node.playsInline = true;
    node.preload = "metadata";
    els.mediaModalBody.appendChild(node);
  } else {
    const node = document.createElement("img");
    node.src = src;
    node.alt = "媒体预览";
    els.mediaModalBody.appendChild(node);
  }
  els.mediaModal.hidden = false;
}

function closeMediaModal() {
  if (!els.mediaModal || els.mediaModal.hidden) return;
  els.mediaModal.hidden = true;
  els.mediaModalBody.replaceChildren();
}

async function openVideoMedia(el) {
  if (el.dataset.loading === "1") return;
  el.dataset.loading = "1";
  const originalHtml = el.innerHTML;
  el.textContent = "加载中…";
  try {
    const cacheKey = mediaCacheKey(el);
    let data = state.mediaCache.get(cacheKey);
    if (!data) {
      data = await apiGet("panel/media", mediaRequestParams(el));
      state.mediaCache.set(cacheKey, data);
    }
    if (!data || data.ok === false) {
      const text = data && data.too_large ? "视频过大，无法在面板内播放" : "视频不可用或已失效";
      toast(text, true);
      return;
    }
    const src = data.data_url || data.url || "";
    if (!src) {
      toast("视频不可用或已失效", true);
      return;
    }
    openMediaModal(src, "video");
  } catch (error) {
    toast(`加载视频失败：${errorMessage(error)}`, true);
  } finally {
    el.dataset.loading = "";
    el.innerHTML = originalHtml;
  }
}

function settingFieldVariables(field) {
  const hint = String(field.hint || "");
  const found = [];
  const pattern = /\{([a-zA-Z_][a-zA-Z0-9_]*)\}/g;
  let match = null;
  while ((match = pattern.exec(hint))) {
    if (!found.includes(match[0])) found.push(match[0]);
  }
  return found;
}

const SETTING_VARIABLE_LABELS = {
  sender_name: "发送者昵称",
  sender_id: "发送者 ID",
  platform: "平台名称",
  msg_type: "消息类型",
  conversation_id: "会话 ID",
  time: "发送时间",
  window: "时间范围",
  count: "条数",
  rule: "规则名",
  sources: "来源会话",
  part: "分批序号",
};

function settingVarsHtml(field, targetId) {
  const variables = settingFieldVariables(field);
  if (variables.length === 0) return "";
  const buttons = variables.map((token) => {
    const name = token.replace(/[{}]/g, "");
    const definition = SETTING_VARIABLE_LABELS[name] || "";
    const tip = definition ? `点击插入 ${token}：${definition}` : `点击插入 ${token}`;
    const aria = definition ? `插入变量 ${token}：${definition}` : `插入变量 ${token}`;
    return `
    <button type="button" class="setting-var-chip" data-insert-var="${escapeHtml(token)}"
      data-var-target="${targetId}" data-tip="${escapeHtml(tip)}" aria-label="${escapeHtml(aria)}">
      <span class="setting-var-name">${escapeHtml(token)}</span>
      ${definition ? `<span class="setting-var-desc">${escapeHtml(definition)}</span>` : ""}
    </button>`;
  }).join("");
  const key = escapeHtml(field.key);
  return `
    <div class="setting-vars" aria-label="可插入变量">
      <span class="setting-vars-label">插入变量</span>
      ${buttons}
      <button type="button" class="setting-var-test" data-template-test="${key}"
        data-template-target="${targetId}" data-tip="用示例数据试算当前模板">测试</button>
    </div>
    <div class="setting-preview" data-template-preview="${key}" hidden>
      <div class="setting-preview-head">
        <span class="setting-preview-title">测试结果</span>
        <span class="setting-preview-note">示例数据</span>
        <button type="button" class="setting-preview-close" data-close-preview>收起</button>
      </div>
      <pre class="setting-preview-body"></pre>
    </div>`;
}

function settingsFieldHtml(field) {
  const key = escapeHtml(field.key);
  const inputId = `setting-${key}`;
  const label = escapeHtml(field.label || field.key);
  const help = fieldHelpHtml(field.hint);
  const wide = field.wide ? " wide" : "";
  const rawText = String(field.value ?? "");
  const defaultTemplate = String(field.default_template || "");
  const useDefaultTemplate = !rawText && Boolean(defaultTemplate);
  const textValue = useDefaultTemplate ? defaultTemplate : rawText;
  const templateAttrs = defaultTemplate
    ? ` data-default-template="${escapeHtml(encodeURIComponent(defaultTemplate))}" data-empty-default="${useDefaultTemplate ? "1" : "0"}"`
    : "";
  if (field.type === "bool") {
    return `
      <div class="setting-item setting-toggle${wide}">
        <div class="setting-toggle-row">
          <span class="field-label">${label}${help}</span>
          <label class="setting-switch">
            <input type="checkbox" id="${inputId}" data-setting-key="${key}"${field.value ? " checked" : ""} />
            <span class="setting-switch-track" aria-hidden="true"></span>
            <span class="setting-switch-text">${field.value ? "已启用" : "已停用"}</span>
          </label>
        </div>
      </div>`;
  }
  if (field.type === "int") {
    return `
      <div class="setting-item${wide}">
        <label class="field-label" for="${inputId}">${label}${help}</label>
        <input class="input" id="${inputId}" type="number" data-setting-key="${key}" min="${Number(field.min ?? 0)}" max="${Number(field.max ?? 1000000)}" step="1" value="${escapeHtml(String(field.value ?? 0))}" />
      </div>`;
  }
  if (field.type === "select") {
    const options = (field.options || []).map((option, index) => {
      const text = (field.labels || [])[index] || option;
      const selected = String(field.value ?? "") === String(option) ? " selected" : "";
      return `<option value="${escapeHtml(option)}"${selected}>${escapeHtml(text)}</option>`;
    }).join("");
    return `
      <div class="setting-item${wide}">
        <label class="field-label" for="${inputId}">${label}${help}</label>
        <select class="select" id="${inputId}" data-setting-key="${key}">${options}</select>
      </div>`;
  }
  if (field.type === "content_types") {
    const chosen = new Set(Array.isArray(field.value) ? field.value : []);
    const chips = (state.settingsData && state.settingsData.content_types || []).map((ct) => `
      <button type="button" class="chip${chosen.has(ct.key) ? " on" : ""}" data-setting-ct="${escapeHtml(ct.key)}">
        ${escapeHtml(ct.label)}
      </button>`).join("");
    return `
      <div class="setting-item${wide}">
        <span class="field-label">${label}${help}</span>
        <div class="chips graph-ct-grid setting-ct-chips" data-setting-ct-group="${key}">${chips}</div>
      </div>`;
  }
  if (field.type === "lines") {
    const text = Array.isArray(field.value) ? field.value.join("\n") : String(field.value || "");
    return `
      <div class="setting-item${wide}">
        <label class="field-label" for="${inputId}">${label}${help}</label>
        <textarea class="textarea" id="${inputId}" data-setting-key="${key}" rows="3" spellcheck="false">${escapeHtml(text)}</textarea>
        ${settingVarsHtml(field, inputId)}
      </div>`;
  }
  if (field.wide) {
    return `
      <div class="setting-item${wide}">
        <label class="field-label" for="${inputId}">${label}${help}</label>
        <textarea class="textarea" id="${inputId}" data-setting-key="${key}"${templateAttrs} rows="3" spellcheck="false">${escapeHtml(textValue)}</textarea>
        ${settingVarsHtml(field, inputId)}
      </div>`;
  }
  return `
    <div class="setting-item${wide}">
      <label class="field-label" for="${inputId}">${label}${help}</label>
      <input class="input" id="${inputId}" type="text" data-setting-key="${key}"${templateAttrs} value="${escapeHtml(textValue)}" />
      ${settingVarsHtml(field, inputId)}
    </div>`;
}

function updateSettingsNav(index) {
  state.settingsActiveGroup = index;
  if (!els.settingsTabs) return;
  for (const button of els.settingsTabs.querySelectorAll("button[data-settings-tab]")) {
    button.classList.toggle("on", Number(button.dataset.settingsTab) === index);
  }
}

function markSettingsDirty() {
  if (state.settingsDirty) return;
  state.settingsDirty = true;
  if (els.settingsUnsaved) els.settingsUnsaved.hidden = false;
}

function insertSettingVariable(button) {
  const targetId = button.dataset.varTarget || "";
  const token = button.dataset.insertVar || "";
  const input = targetId ? document.getElementById(targetId) : null;
  if (!input || !token) return;
  const value = String(input.value || "");
  const rawStart = input.selectionStart;
  const rawEnd = input.selectionEnd;
  const start = typeof rawStart === "number" ? rawStart : value.length;
  const end = typeof rawEnd === "number" ? rawEnd : start;
  if (typeof input.setRangeText === "function") {
    input.setRangeText(token, start, end, "end");
  } else {
    input.value = value.slice(0, start) + token + value.slice(end);
    input.selectionStart = start + token.length;
    input.selectionEnd = start + token.length;
  }
  input.focus();
  markSettingsDirty();
  const item = input.closest ? input.closest(".setting-item") : null;
  const preview = item ? item.querySelector("[data-template-preview]") : null;
  if (preview) preview.hidden = true;
}

async function testSettingTemplate(button) {
  const key = button.dataset.templateTest || "";
  const targetId = button.dataset.templateTarget || "";
  const input = targetId ? document.getElementById(targetId) : null;
  const item = button.closest(".setting-item");
  const preview = item ? item.querySelector("[data-template-preview]") : null;
  const body = preview ? preview.querySelector(".setting-preview-body") : null;
  if (!key || !input || !preview || !body) return;
  preview.hidden = false;
  preview.classList.remove("is-error");
  body.textContent = "正在测试…";
  try {
    const result = await apiPost("panel/action", { action: "template_preview", key, template: input.value });
    body.textContent = (result && result.message) || "";
  } catch (error) {
    preview.classList.add("is-error");
    body.textContent = `测试失败：${errorMessage(error)}`;
  }
}

function syncSettingsSpy() {
  if (!els.settingsGroups) return;
  const sections = Array.from(els.settingsGroups.querySelectorAll("[data-settings-group]"));
  if (sections.length === 0) return;
  const line = els.settingsGroups.scrollTop + 24;
  let active = 0;
  for (const section of sections) {
    if (section.offsetTop <= line) active = Number(section.dataset.settingsGroup);
  }
  if (active !== state.settingsActiveGroup) updateSettingsNav(active);
}

function renderSettings() {
  const data = state.settingsData;
  const groups = data && Array.isArray(data.groups) ? data.groups : [];
  if (!els.settingsGroups || !els.settingsEmpty) return;
  els.settingsEmpty.hidden = groups.length > 0;
  if (groups.length === 0) {
    if (els.settingsTabs) els.settingsTabs.innerHTML = "";
    els.settingsGroups.innerHTML = "";
    if (els.settingsTotalCount) els.settingsTotalCount.textContent = "";
    return;
  }
  let active = Number.isInteger(state.settingsActiveGroup) ? state.settingsActiveGroup : 0;
  if (active < 0 || active >= groups.length) active = 0;
  state.settingsActiveGroup = active;
  if (els.settingsTotalCount) els.settingsTotalCount.textContent = `${groups.length} 类`;
  if (els.settingsTabs) {
    els.settingsTabs.innerHTML = groups.map((group, index) => `
      <button type="button" class="settings-tab${index === active ? " on" : ""}" data-settings-tab="${index}">
        <span>${escapeHtml(group.title || "")}</span>
        <span class="settings-tab-count">${(group.fields || []).length}</span>
      </button>`).join("");
  }
  els.settingsGroups.innerHTML = groups.map((group, index) => `
    <section class="settings-group" data-settings-group="${index}">
      <div class="settings-group-head">
        <h3 class="settings-group-title">${escapeHtml(group.title || "")}</h3>
        <span class="settings-group-count">${(group.fields || []).length} 项</span>
      </div>
      <div class="settings-grid">
        ${(group.fields || []).map(settingsFieldHtml).join("")}
      </div>
    </section>`).join("");
  if (els.settingsUnsaved) els.settingsUnsaved.hidden = !state.settingsDirty;
}

async function loadSettings() {
  try {
    const data = await apiGet("panel/settings");
    state.settingsData = data;
    state.settingsDirty = false;
    renderSettings();
  } catch (error) {
    toast(`加载全局设置失败：${errorMessage(error)}`, true);
  }
}

function collectSettingsValues() {
  const values = {};
  const data = state.settingsData;
  if (!data) return values;
  for (const group of data.groups || []) {
    for (const field of group.fields || []) {
      if (field.type === "content_types") {
        const container = els.settingsGroups.querySelector(`[data-setting-ct-group="${field.key}"]`);
        values[field.key] = container
          ? Array.from(container.querySelectorAll(".chip.on"))
            .map((chip) => chip.dataset.settingCt)
            .filter(Boolean)
          : [];
        continue;
      }
      const el = els.settingsGroups.querySelector(`[data-setting-key="${field.key}"]`);
      if (!el) continue;
      if (field.type === "bool") {
        values[field.key] = Boolean(el.checked);
      } else if (field.type === "int") {
        const n = Number(el.value);
        values[field.key] = Number.isFinite(n) ? Math.floor(n) : 0;
      } else {
        let value = el.value;
        if (el.dataset.emptyDefault === "1" && el.dataset.defaultTemplate) {
          const original = decodeURIComponent(el.dataset.defaultTemplate);
          if (value === original) value = "";
        }
        values[field.key] = value;
      }
    }
  }
  return values;
}

async function saveSettings() {
  try {
    const result = await apiPost("panel/action", {
      action: "settings_update",
      values: collectSettingsValues(),
    });
    toast((result && result.message) || "全局设置已保存");
    state.settingsDirty = false;
    if (els.settingsUnsaved) els.settingsUnsaved.hidden = true;
    await loadSettings();
    await refreshAll();
  } catch (error) {
    toast(`保存全局设置失败：${errorMessage(error)}`, true);
  }
}

function splitUmoLines(value) {
  return String(value || "").split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
}

function renderUmoPickerBots() {
  if (!els.umoPickerBot) return;
  const bots = new Map();
  for (const item of state.umoPickerUmos) {
    const platform = String(item.platform || "").trim();
    if (!platform || bots.has(platform)) continue;
    bots.set(platform, item.bot_label || `${item.platform_label || platform}（${platform}）`);
  }
  els.umoPickerBot.innerHTML = `<option value="">全部机器人</option>` + Array.from(bots.entries())
    .map(([platform, label]) => `<option value="${escapeHtml(platform)}">${escapeHtml(label)}</option>`)
    .join("");
  els.umoPickerBot.value = "";
}

function renderUmoPickerList() {
  if (!els.umoPickerList) return;
  const query = String(els.umoPickerSearch.value || "").trim().toLowerCase();
  const botFilter = els.umoPickerBot ? els.umoPickerBot.value : "";
  const rows = state.umoPickerUmos.filter((item) => {
    if (botFilter && String(item.platform || "") !== botFilter) return false;
    if (!query) return true;
    return [item.name, item.display_name, item.auto_name, item.user_alias, item.umo, item.session_id, item.platform, item.platform_label, item.message_type_label, item.bot_label]
      .some((v) => String(v || "").toLowerCase().includes(query));
  });
  if (rows.length === 0) {
    els.umoPickerList.innerHTML = `<li class="umo-picker-empty">${query ? "没有匹配的会话；可直接关闭后在文本框手动输入" : "还没有记录过的会话；可直接关闭后手动输入"}</li>`;
  } else {
    els.umoPickerList.innerHTML = rows.map((item) => {
      const selected = state.umoPickerSelected.has(item.umo);
      const meta = [item.bot_label || item.platform_label, item.message_type_label].filter(Boolean).join(" · ");
      return `
        <li class="umo-picker-item${selected ? " is-selected" : ""}" data-umo="${escapeHtml(item.umo)}">
          <input type="checkbox" ${selected ? "checked" : ""} aria-label="选择 ${escapeHtml(item.name || item.umo)}" />
          <span class="umo-picker-main">
            <span class="umo-picker-name">${escapeHtml(item.display_name || item.name || item.session_id || item.umo)}</span>
            <span class="umo-picker-meta">${escapeHtml(meta)} ${item.session_id ? `· ID ${escapeHtml(item.session_id)}` : ""}</span>
            <span class="umo-picker-id">${escapeHtml(item.umo)}</span>
          </span>
        </li>`;
    }).join("");
  }
  const count = state.umoPickerSelected.size;
  els.umoPickerHint.textContent = `已选 ${count} 个`;
  els.umoPickerOk.textContent = count ? `确认（${count}）` : "确认";
}

async function openUmoPicker(targetId) {
  const textarea = document.getElementById(targetId);
  if (!textarea || !els.umoPicker) return;
  state.umoPickerTarget = targetId;
  state.umoPickerSelected = new Set(splitUmoLines(textarea.value));
  els.umoPickerTitle.textContent = targetId.includes("source") ? "选择来源会话" : "选择目标会话";
  els.umoPickerSearch.value = "";
  els.umoPickerList.innerHTML = '<li class="umo-picker-empty">正在读取会话列表…</li>';
  els.umoPickerHint.textContent = "";
  els.umoPicker.hidden = false;
  try {
    const data = await apiGet("panel/umos");
    state.umoPickerUmos = Array.isArray(data.umos) ? data.umos : [];
  } catch (error) {
    state.umoPickerUmos = [];
    toast(`读取会话列表失败：${errorMessage(error)}`, true);
  }
  if (els.umoPicker.hidden) return;
  renderUmoPickerBots();
  renderUmoPickerList();
  setTimeout(() => {
    els.umoPickerSearch.focus();
    els.umoPickerSearch.select();
  }, 30);
}

function closeUmoPicker(apply) {
  if (!els.umoPicker || els.umoPicker.hidden) return;
  if (apply) {
    const textarea = document.getElementById(state.umoPickerTarget);
    if (textarea) {
      const existing = splitUmoLines(textarea.value);
      const known = new Set(state.umoPickerUmos.map((item) => item.umo));
      const manual = existing.filter((umo) => !known.has(umo));
      const next = [];
      for (const umo of [...manual, ...state.umoPickerSelected]) {
        if (umo && !next.includes(umo)) next.push(umo);
      }
      textarea.value = next.join("\n");
    }
  }
  els.umoPicker.hidden = true;
}

function bindEvents() {
  document.addEventListener("pointerover", (event) => {
    const target = event.target.closest ? event.target.closest("[data-tip]") : null;
    if (target) positionFieldTooltip(target);
  });
  document.addEventListener("pointerout", (event) => {
    const target = event.target.closest ? event.target.closest("[data-tip]") : null;
    if (!target) return;
    const related = event.relatedTarget && event.relatedTarget.closest ? event.relatedTarget.closest("[data-tip]") : null;
    if (related === target) return;
    hideFieldTooltip();
  });
  document.addEventListener("focusin", (event) => {
    const target = event.target.closest ? event.target.closest("[data-tip]") : null;
    if (target) positionFieldTooltip(target);
  });
  document.addEventListener("focusout", (event) => {
    if (event.target.closest && event.target.closest("[data-tip]")) hideFieldTooltip();
  });
  document.addEventListener("click", (event) => {
    const help = event.target.closest ? event.target.closest(".field-help") : null;
    if (!help) return;
    event.preventDefault();
    event.stopPropagation();
  }, true);
  document.addEventListener("click", (event) => {
    const toggle = event.target.closest ? event.target.closest("button[data-text-toggle]") : null;
    if (!toggle) return;
    const key = toggle.dataset.textToggle || "";
    const wrap = toggle.closest(".text-collapse");
    if (!wrap || !key) return;
    event.preventDefault();
    const expanded = wrap.classList.toggle("is-expanded");
    if (expanded) state.expandedText.add(key);
    else state.expandedText.delete(key);
    toggle.setAttribute("aria-expanded", expanded ? "true" : "false");
    toggle.title = expanded ? "收起内容" : "展开查看完整内容";
    const label = toggle.querySelector("[data-text-toggle-label]");
    if (label) label.textContent = expanded ? "收起" : "展开全文";
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") hideFieldTooltip();
  });
  document.addEventListener("scroll", hideFieldTooltip, true);
  window.addEventListener("resize", hideFieldTooltip);

  els.tabs.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-tab]");
    if (button) switchTab(button.dataset.tab);
  });
  bindStatCards();
  for (const button of document.querySelectorAll("[data-chat-side-toggle]")) {
    button.addEventListener("click", () => {
      state.chatSide = state.chatSide === "right" ? "left" : "right";
      applyChatSide();
      apiPost("panel/action", { action: "ui_prefs_update", chat_side: state.chatSide })
        .catch(() => {});
    });
  }

  els.panelModeSwitch.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-mode]");
    if (!button) return;
    applyPanelMode(button.dataset.mode);
  });
  els.graphRuleTitle.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      els.graphRuleTitle.blur();
    } else if (event.key === "Escape") {
      event.preventDefault();
      els.graphRuleTitle.textContent = els.graphRuleTitle.dataset.initial || "";
      els.graphRuleTitle.blur();
    }
  });
  els.graphRuleTitle.addEventListener("blur", async () => {
    if (!state.graphSelected || state.graphSelected.type !== "rule") return;
    const rule = state.rules.find((item) => item.id === state.graphSelected.id);
    if (!rule) return;
    const next = els.graphRuleTitle.textContent.replace(/\s+/g, " ").trim().slice(0, 60);
    const initial = String(els.graphRuleTitle.dataset.initial || "").trim();
    if (next === initial) return;
    await performAction("rule_remark", { id: rule.id, remark: next });
    renderGraphEditor();
  });
  els.btnSettingsSave.addEventListener("click", () => saveSettings());
  els.settingsTabs.addEventListener("click", (event) => {
    const tab = event.target.closest("button[data-settings-tab]");
    if (!tab) return;
    const index = Number(tab.dataset.settingsTab);
    if (!Number.isInteger(index)) return;
    updateSettingsNav(index);
    const section = els.settingsGroups.querySelector(`[data-settings-group="${index}"]`);
    if (section) {
      state.settingsSpyLocked = true;
      if (state.settingsSpyTimer) clearTimeout(state.settingsSpyTimer);
      state.settingsSpyTimer = setTimeout(() => {
        state.settingsSpyLocked = false;
        state.settingsSpyTimer = null;
      }, 600);
      els.settingsGroups.scrollTo({ top: Math.max(0, section.offsetTop - 8), behavior: "smooth" });
    }
  });
  els.settingsGroups.addEventListener("scroll", () => {
    if (state.settingsSpyLocked) return;
    if (state.settingsSpyFrame !== null) return;
    state.settingsSpyFrame = requestAnimationFrame(() => {
      state.settingsSpyFrame = null;
      if (!state.settingsSpyLocked) syncSettingsSpy();
    });
  });
  els.settingsGroups.addEventListener("click", (event) => {
    const testButton = event.target.closest("button[data-template-test]");
    if (testButton) {
      testSettingTemplate(testButton);
      return;
    }
    const closeButton = event.target.closest("button[data-close-preview]");
    if (closeButton) {
      const preview = closeButton.closest("[data-template-preview]");
      if (preview) preview.hidden = true;
      return;
    }
    const varButton = event.target.closest("button[data-insert-var]");
    if (varButton) {
      insertSettingVariable(varButton);
      return;
    }
    const chip = event.target.closest(".chip[data-setting-ct]");
    if (!chip) return;
    chip.classList.toggle("on");
    markSettingsDirty();
  });
  els.settingsGroups.addEventListener("input", (event) => {
    if (event.target.closest && event.target.closest("[data-setting-key]")) {
      const item = event.target.closest(".setting-item");
      const preview = item ? item.querySelector("[data-template-preview]") : null;
      if (preview) preview.hidden = true;
      markSettingsDirty();
    }
  });
  els.settingsGroups.addEventListener("change", (event) => {
    const input = event.target.closest ? event.target.closest("input[type='checkbox'][data-setting-key]") : null;
    if (!input) return;
    const label = input.closest(".setting-switch");
    const text = label ? label.querySelector(".setting-switch-text") : null;
    if (text) text.textContent = input.checked ? "已启用" : "已停用";
    markSettingsDirty();
  });

  els.recordList.addEventListener("click", (event) => {
    const row = event.target.closest ? event.target.closest("button[data-record-key]") : null;
    if (!row) return;
    const key = row.dataset.recordKey || "";
    if (!key || key === state.recordActiveKey) return;
    state.recordActiveKey = key;
    state.recordSignature = "";
    renderRecords();
  });

  els.recordFilters.addEventListener("click", (event) => {
    const chip = event.target.closest(".chip[data-status]");
    if (!chip) return;
    state.recordStatus = chip.dataset.status;
    for (const item of els.recordFilters.querySelectorAll(".chip")) {
      item.classList.toggle("on", item === chip);
    }
    state.recordActiveKey = null;
    state.recordSignature = "";
    updateRecordsClearLabel();
    updateRecordsEmptyText();
    loadRecords();
  });

  els.recordMergePools.addEventListener("change", () => {
    state.recordMergePools = els.recordMergePools.checked;
    state.recordActiveKey = null;
    state.recordSignature = "";
    renderRecords();
    apiPost("panel/action", {
      action: "ui_prefs_update",
      records_merge_pools: state.recordMergePools,
    }).catch(() => {});
  });

  els.recordSearch.addEventListener("input", () => {
    if (state.searchTimer) clearTimeout(state.searchTimer);
    state.searchTimer = setTimeout(() => {
      state.recordKeyword = els.recordSearch.value.trim();
      state.recordActiveKey = null;
      state.recordSignature = "";
      updateRecordsEmptyText();
      loadRecords();
    }, SEARCH_DEBOUNCE_MS);
  });

  els.btnRecordsClear.addEventListener("click", async () => {
    const status = state.recordStatus === "all" ? "" : state.recordStatus;
    const label = RECORD_STATUS_LABEL[state.recordStatus] || "";
    const title = label ? `清空${label}记录？` : "清空全部转发记录？";
    const desc = label
      ? `只会清空当前筛选（${label}）的记录，其他状态的记录保留；不影响队列与汇总池。`
      : "只会清空本次运行的全部转发记录，不影响队列与汇总池。";
    const ok = await confirmAction(title, desc, label ? `清空${label}` : "清空");
    if (!ok) return;
    await performAction("records_clear", { status });
    state.recordActiveKey = null;
    await loadRecords();
  });

  els.btnRefresh.addEventListener("click", () => refreshAll());

  els.btnRuleAdd.addEventListener("click", () => {
    els.ruleForm.hidden = !els.ruleForm.hidden;
    if (!els.ruleForm.hidden) {
      els.ruleHideHeader.checked = Boolean(state.defaultHideHeader);
      els.ruleSources.focus();
    }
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
  bindInlineSettings(els.queueStatus, () => state.queue && state.queue.settings);
  bindInlineSettings(els.digestStatus, () => state.digest && state.digest.settings);
  bindStatCards(els.queueStatus);
  bindStatCards(els.digestStatus);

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
      state.graphViewTouched = true;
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
    state.graphViewTouched = true;
    state.graphFitPending = false;
    applyGraphView();
  }, { passive: false });
  els.graphCanvas.addEventListener("dblclick", (event) => {
    if (event.target.closest && event.target.closest(".gnode, .graph-editor")) return;
    state.graphViewTouched = false;
    fitGraphView();
  });
  els.btnGraphReset.addEventListener("click", () => {
    state.graphPositions = {};
    state.graphDragged = new Set();
    state.graphViewTouched = false;
    renderGraph();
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
    const rawCooldown = els.graphCooldown.value.trim();
    let cooldownSeconds = "inherit";
    if (rawCooldown !== "") {
      const parsed = Number(rawCooldown);
      if (!Number.isFinite(parsed) || parsed < 0 || parsed > 86400) {
        toast("冷却时间需为 0–86400 秒的整数", true);
        return;
      }
      cooldownSeconds = Math.floor(parsed);
    }
    const payload = {
      id,
      hide_header: els.graphHideHeader.checked,
      sources: els.graphSources.value.trim(),
      targets: els.graphTargets.value.trim(),
      filter_mode: els.graphFilterMode.value,
      filter_patterns: els.graphFilterPatterns.value.trim(),
      sender_filter_mode: els.graphSenderFilterMode.value,
      sender_filter_list: els.graphSenderFilterList.value.trim(),
      content_types: inherit ? "inherit" : keys,
      cooldown_seconds: cooldownSeconds,
      queue_max_size: Number(els.graphQueueMax.value) || 0,
      download_media_before_send: els.graphDownloadMedia.value,
      at_nickname_lookup: els.graphAtLookup.value,
      use_proxy: els.graphUseProxy.checked,
      proxy_url: els.graphProxyUrl.value.trim(),
      mode,
    };
    if (mode === "queue") {
      payload.queue_interval_seconds = Number(els.graphQueueInterval.value) || 0;
    } else if (mode === "digest") {
      payload.digest_interval_minutes = Number(els.graphDigestMinutes.value) || 0;
      payload.digest_daily_at = els.graphDigestDaily.value.trim();
      payload.digest_also_send = els.graphDigestAlso.checked;
      payload.digest_content_types = Array.from(els.graphDigestContentTypes.querySelectorAll(".chip.on"))
        .map((chip) => chip.dataset.dct)
        .filter(Boolean);
      payload.digest_preserve_forward = els.graphDigestPreserve.value;
      payload.digest_unpooled_interval_seconds = Number(els.graphDigestUnpooled.value) || 0;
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
    const selected = chip.classList.toggle("on");
    const outsideGlobal = !(state.defaultContentTypes || []).includes(chip.dataset.ct || "");
    chip.classList.toggle("is-global-off", !selected && outsideGlobal);
    chip.classList.toggle("is-custom-on", selected && outsideGlobal);
    const label = chip.textContent.trim();
    if (outsideGlobal) {
      chip.title = selected
        ? `${label}（规则已选中，不在全局默认内容类型中）`
        : `${label}（不在全局默认内容类型中）`;
    } else {
      chip.title = label;
    }
  });
  els.graphContentInherit.addEventListener("change", () => {
    els.graphContentTypes.classList.toggle("is-disabled", els.graphContentInherit.checked);
    updateGraphInheritFields();
  });
  els.graphFilterMode.addEventListener("change", () => updateGraphInheritFields());
  els.graphSenderFilterMode.addEventListener("change", () => updateGraphInheritFields());
  els.graphDigestAlso.addEventListener("change", () => updateGraphDigestUnpooledVisibility());
  els.graphDigestContentTypes.addEventListener("click", (event) => {
    const chip = event.target.closest(".chip[data-dct]");
    if (!chip) return;
    chip.classList.toggle("on");
  });
  els.graphUseProxy.addEventListener("change", () => {
    els.graphProxyUrl.disabled = !els.graphUseProxy.checked;
    updateGraphInheritFields();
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
  els.ruleForm.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-umo-pick]");
    if (!button) return;
    event.preventDefault();
    openUmoPicker(button.dataset.umoPick);
  });
  els.graphForm.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-umo-pick]");
    if (!button) return;
    event.preventDefault();
    openUmoPicker(button.dataset.umoPick);
  });
  els.umoPickerList.addEventListener("click", (event) => {
    const item = event.target.closest(".umo-picker-item[data-umo]");
    if (!item) return;
    const umo = item.dataset.umo || "";
    const checkbox = item.querySelector("input[type=checkbox]");
    if (event.target === checkbox) {
      if (checkbox.checked) state.umoPickerSelected.add(umo);
      else state.umoPickerSelected.delete(umo);
    } else {
      if (state.umoPickerSelected.has(umo)) state.umoPickerSelected.delete(umo);
      else state.umoPickerSelected.add(umo);
      if (checkbox) checkbox.checked = state.umoPickerSelected.has(umo);
    }
    item.classList.toggle("is-selected", state.umoPickerSelected.has(umo));
    const count = state.umoPickerSelected.size;
    els.umoPickerHint.textContent = `已选 ${count} 个`;
    els.umoPickerOk.textContent = count ? `确认（${count}）` : "确认";
  });
  els.umoPickerSearch.addEventListener("input", () => renderUmoPickerList());
  els.umoPickerBot.addEventListener("change", () => renderUmoPickerList());
  els.umoPickerOk.addEventListener("click", () => closeUmoPicker(true));
  els.umoPickerCancel.addEventListener("click", () => closeUmoPicker(false));
  els.umoPicker.addEventListener("click", (event) => {
    if (event.target === els.umoPicker) closeUmoPicker(false);
  });
  els.graphRuleId.addEventListener("click", () => openRuleMoveModal());
  els.graphRuleId.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      els.graphRuleId.click();
    }
  });
  els.graphEnabled.addEventListener("click", async () => {
    if (!state.graphSelected || state.graphSelected.type !== "rule") return;
    const nextEnabled = els.graphEnabled.dataset.enabled !== "1";
    await performAction("rule_toggle", { id: state.graphSelected.id, enabled: nextEnabled });
    renderGraphEditor();
  });
  els.ruleMoveUp.addEventListener("click", () => moveSelectedRule(-1));
  els.ruleMoveDown.addEventListener("click", () => moveSelectedRule(1));
  els.ruleMoveApply.addEventListener("click", async () => {
    await moveSelectedRuleTo(Number(els.ruleMoveInput.value));
  });
  els.ruleMoveInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      els.ruleMoveApply.click();
    }
  });
  els.ruleMoveClose.addEventListener("click", () => closeRuleMoveModal());
  els.ruleMoveModal.addEventListener("click", (event) => {
    if (event.target === els.ruleMoveModal) closeRuleMoveModal();
  });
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
    els.ruleHideHeader.checked = Boolean(state.defaultHideHeader);
    els.ruleForm.hidden = false;
    state.graphSelected = null;
    updateGraphSelectionClasses();
    renderGraphEditor();
    els.ruleTargets.focus();
    els.ruleForm.scrollIntoView({ block: "nearest" });
  });
  els.graphSourceRules.addEventListener("click", handleGraphClickEditor);
  setupDragSort(els.graphSourceRules, {
    item: "li.source-rule",
    onReorder: (order) => {
      if (!state.graphSelected || state.graphSelected.type !== "source") return;
      const group = state.graphGroups.find((item) => item.key === state.graphSelected.key);
      if (!group) return;
      const groupIds = new Set(group.rules.map((rule) => rule.id));
      const globalOrder = state.rules.map((rule) => rule.id);
      const slots = globalOrder
        .map((id, index) => (groupIds.has(id) ? index : -1))
        .filter((index) => index >= 0);
      const moved = order.map((raw) => Number(raw)).filter((id) => Number.isInteger(id));
      if (moved.length !== slots.length) {
        renderGraphEditor();
        return;
      }
      const nextOrder = globalOrder.slice();
      slots.forEach((slot, index) => {
        nextOrder[slot] = moved[index];
      });
      performAction("rule_reorder", { order: nextOrder }).then(() => renderGraphEditor());
    },
    onCancel: () => renderGraphEditor(),
  });

  setupDragSort(els.queueEntries, {
    item: "li.queue-item",
    group: ".chat-conversation[data-rule-key]",
    wholeItem: true,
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
    wholeItem: true,
    onReorder: (order, groupEl) => {
      const poolKey = groupEl && groupEl.dataset ? groupEl.dataset.poolKey : "";
      if (!poolKey) return;
      performAction("digest_item_reorder", { pool: poolKey, order });
    },
    onCancel: renderDigest,
  });

  els.digestPools.addEventListener("click", handleDigestClick);

  els.modalOk.addEventListener("click", () => {
    const value = els.modalInput.hidden ? true : els.modalInput.value;
    closeModal(value);
  });
  els.modalCancel.addEventListener("click", () => closeModal(null));
  els.mediaModalClose.addEventListener("click", () => closeMediaModal());
  els.mediaModal.addEventListener("click", (event) => {
    if (event.target === els.mediaModal) closeMediaModal();
  });
  document.addEventListener("click", (event) => {
    const trigger = event.target.closest ? event.target.closest(".media-video-trigger") : null;
    if (trigger) openVideoMedia(trigger);
  });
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
    if (els.umoPicker && !els.umoPicker.hidden) {
      closeUmoPicker(false);
      return;
    }
    if (els.ruleMoveModal && !els.ruleMoveModal.hidden) {
      closeRuleMoveModal();
      return;
    }
    if (els.mediaModal && !els.mediaModal.hidden) {
      closeMediaModal();
      return;
    }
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

  window.addEventListener("resize", () => {
    if (state.tab === "graph") {
      if (!state.graphViewTouched) fitGraphView();
      if (state.graphSelected && !els.graphEditor.hidden) {
        positionGraphEditor(selectedGraphNode());
      }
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
  // 页面顶部用插件名（宿主下发的 displayName）；声明里的 views.title 与插件
  // display_name 同名，取不到上下文时两者回落成同一个名字
  const pluginName = context && typeof context.displayName === "string"
    ? context.displayName.trim()
    : "";
  const title = pluginName || t("views.forward_panel.title", "跨平台消息转发");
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
  applyPanelMode(state.panelMode);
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
