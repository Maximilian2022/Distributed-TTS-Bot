// TTS Bot WebUI JavaScript

let currentVoiceSettings = null;
let currentSelectedSpeakerId = null;
let currentUserName = "";
let availableVoices = [];
let previewAudio = new Audio();
let logInterval = null;

let userGuilds = [];
let currentGuildId = null;
let currentGuildPerms = { is_admin: false, has_role: false };
let guildRoles = [];

document.addEventListener("DOMContentLoaded", () => {
  setupTabs();
  updateVolunteerOneliner();
  initDynamicRedirectUri();
  initAppLoginUsername();
  if (typeof initCommonDictListeners === "function") initCommonDictListeners();
  if (typeof initUserDictListeners === "function") initUserDictListeners();

  // ログイン済みの場合にデータを初期ロード
  if (window.APP_IS_LOGGED_IN) {
    updatePermissionsUI();
    loadUserProfile();
    if (typeof loadUserDict === "function") loadUserDict();
    loadVoices();
    loadGuilds();
    loadCharacterTerms();
    loadStats();
    loadCredentials();
  }
  renderCharacterTermsTable();
});

function safeEncodeAttrUri(value) {
  return encodeURIComponent(String(value ?? "")).replace(/[!'()*]/g, (c) => "%" + c.charCodeAt(0).toString(16).toUpperCase());
}

function safeExternalUrl(rawUrl) {
  const s = String(rawUrl ?? "").trim();
  if (/^https?:\/\//i.test(s)) {
    return escapeHtml(s);
  }
  return "#";
}

// --- トースト通知 ---
function showToast(message, type = "success") {
  const container = document.getElementById("toast-container");
  if (!container) return;

  const toast = document.createElement("div");
  toast.className = `toast ${type}`;
  
  const iconSpan = document.createElement("span");
  iconSpan.textContent = type === 'success' ? '✅' : '❌';
  
  const msgSpan = document.createElement("span");
  msgSpan.textContent = message || '';
  
  toast.appendChild(iconSpan);
  toast.appendChild(msgSpan);
  container.appendChild(toast);

  setTimeout(() => {
    toast.style.opacity = '0';
    toast.style.transform = 'translateY(10px)';
    toast.style.transition = 'all 0.3s ease';
    setTimeout(() => toast.remove(), 300);
  }, 3500);
}

// --- タブ＆サブタブ切り替え ---
const SUBTAB_MAPPING = {
  // 旧タブ名/サブタブ名 -> { parent: 親タブID, subtab: サブタブID }
  "dict": { parent: "words", subtab: "dict" },
  "ng": { parent: "words", subtab: "ng" },
  "sound-effects": { parent: "words", subtab: "sound-effects" },
  "words": { parent: "words", subtab: "dict" },
  "my-dict": { parent: "words", subtab: "my-dict" },
  "common-dict": { parent: "words", subtab: "common-dict" },
  "config": { parent: "server", subtab: "config" },
  "member-voices": { parent: "server", subtab: "member-voices" },
  "webhooks": { parent: "server", subtab: "webhooks" },
  "server-voices": { parent: "server", subtab: "server-voices" },
  "server": { parent: "server", subtab: "config" },
  "bots": { parent: "infrastructure", subtab: "bots" },
  "system": { parent: "infrastructure", subtab: "system" },
  "credentials": { parent: "infrastructure", subtab: "credentials" },
  "voice-clone": { parent: "infrastructure", subtab: "voice-clone" },
  "logs": { parent: "infrastructure", subtab: "logs" },
  "workers": { parent: "infrastructure", subtab: "workers" },
  "models": { parent: "infrastructure", subtab: "models" },
  "cache": { parent: "infrastructure", subtab: "cache" },
  "infrastructure": { parent: "infrastructure", subtab: "system" },
  "voice": { parent: "voice", subtab: "voice" },
  "my-voice-clone": { parent: "voice", subtab: "my-voice-clone" },
  "volunteer": { parent: "volunteer", subtab: null },
  "help": { parent: "help", subtab: null }
};

// 指定したサブタブが画面に表示されているか (親タブが隠れている場合は false)
function isSubtabVisible(subtabId) {
  const pane = document.getElementById(`subtab-${subtabId}`);
  if (!pane || !pane.classList.contains("active")) return false;
  const parentPane = pane.closest(".tab-pane");
  return Boolean(parentPane && parentPane.classList.contains("active"));
}

function canOpenTab(parentTabId) {
  const isSystemAdmin = Boolean(window.APP_USER_DATA && window.APP_USER_DATA.is_admin);
  if (parentTabId === "infrastructure") return isSystemAdmin;
  if (parentTabId === "server") return Boolean(currentGuildPerms.has_role || currentGuildPerms.is_admin || isSystemAdmin);
  return true;
}

function triggerTabDataLoad(activeSubOrTab) {
  // --- 表示していないページの定期更新を止める ---
  if (activeSubOrTab !== "credentials" && typeof stopHayamimiDeployPolling === "function") {
    stopHayamimiDeployPolling();
  }
  if (activeSubOrTab !== "my-voice-clone" && typeof stopMyVoiceCloneProgressPolling === "function") {
    stopMyVoiceCloneProgressPolling();
  }
  if (activeSubOrTab !== "voice-clone" && typeof stopAdminVoiceClonePolling === "function") {
    stopAdminVoiceClonePolling();
  }
  if (activeSubOrTab !== "bots" && activeSubOrTab !== "workers" && typeof stopWorkerNodesPolling === "function") {
    stopWorkerNodesPolling();
  }
  if (activeSubOrTab !== "workers" && activeSubOrTab !== "volunteer" && typeof _stopModalPolling === "function") {
    _stopModalPolling();
  }
  if (activeSubOrTab !== "system" && activeSubOrTab !== "workers") {
    stopSystemMetricsPolling();
  }
  if (activeSubOrTab !== "logs") {
    if (typeof logInterval !== "undefined" && logInterval) {
      clearInterval(logInterval);
      logInterval = null;
      const logChk = document.getElementById("log-auto-refresh-check");
      if (logChk) logChk.checked = false;
    }
    if (typeof workerLogInterval !== "undefined" && workerLogInterval) {
      clearInterval(workerLogInterval);
      workerLogInterval = null;
      const chk = document.getElementById("worker-log-auto-refresh");
      if (chk) chk.checked = false;
    }
  }

  // --- 表示するページのデータを読み込む ---
  if (activeSubOrTab === "my-voice-clone") {
    if (typeof loadMyVoiceCloneProgress === "function") loadMyVoiceCloneProgress();
  }
  if (activeSubOrTab === "system") {
    loadStats(currentGuildId);
    startSystemMetricsPolling();
    if (latestMetricsData) {
      setTimeout(() => renderSystemMetricsUI(latestMetricsData), 50);
    }
  }
  if (activeSubOrTab === "logs") {
    loadLogs();
    loadWorkerLogs(false);
  }
  if (activeSubOrTab === "bots") {
    loadBotSlots();
    startWorkerNodesPolling();
  }
  if (activeSubOrTab === "workers") {
    startWorkerNodesPolling();
    if (typeof loadTierRouting === "function") loadTierRouting();
    if (typeof loadModalWorkers === "function") loadModalWorkers("admin");
    startSystemMetricsPolling();
    if (latestMetricsData) {
      setTimeout(() => renderSystemMetricsUI(latestMetricsData), 50);
    }
  }
  if (activeSubOrTab === "voice-clone") {
    if (typeof loadAdminVoiceCloneOverview === "function") loadAdminVoiceCloneOverview();
  }
  if (activeSubOrTab === "models") {
    if (currentGuildId) {
      checkModelsStatus();
      loadMyCoeiroinkList(1);
    }
  }
  if (activeSubOrTab === "cache") {
    loadStats(currentGuildId);
    if (currentGuildId) {
      loadCacheExplorerFiles();
      loadCacheStatsSummary();
    }
    if (typeof loadSpeculativeCacheStatus === "function") {
      loadSpeculativeCacheStatus();
    }
  }
  if (activeSubOrTab === "credentials") {
    loadCredentials();
    if (typeof loadHayamimiDeployOverview === "function") loadHayamimiDeployOverview();
  }
  if (activeSubOrTab === "dict") {
    if (currentGuildId) loadDictionary(currentGuildId);
  }
  if (activeSubOrTab === "my-dict") {
    if (typeof loadUserDict === "function") loadUserDict();
  }
  if (activeSubOrTab === "common-dict") {
    if (typeof loadEnglishDict === "function") loadEnglishDict();
    if (typeof loadCommonDict === "function") loadCommonDict();
  }
  if (activeSubOrTab === "ng") {
    if (currentGuildId) loadNgWords(currentGuildId);
  }
  if (activeSubOrTab === "sound-effects") {
    loadSoundEffects();
  }
  if (activeSubOrTab === "config") {
    if (currentGuildId) loadBotConfig(currentGuildId);
  }
  if (activeSubOrTab === "member-voices") {
    if (currentGuildId) loadMemberVoices(currentGuildId);
  }
  if (activeSubOrTab === "webhooks") {
    if (currentGuildId) loadWebhooks(currentGuildId);
  }
  if (activeSubOrTab === "volunteer") {
    updateVolunteerOneliner();
    loadVolunteerTokens();
    if (typeof loadModalWorkers === "function") loadModalWorkers("volunteer");
  }
  if (activeSubOrTab === "help") {
    renderCharacterTermsTable();
  }
}

function switchSubtab(parentTabId, subtabId) {
  const parentPane = document.getElementById(`tab-${parentTabId}`);
  if (!parentPane) return;

  const subBtns = parentPane.querySelectorAll(".sub-tab-btn");
  const subPanes = parentPane.querySelectorAll(".sub-tab-pane");

  subBtns.forEach(btn => {
    if (btn.dataset.subtab === subtabId) {
      btn.classList.add("active");
    } else {
      btn.classList.remove("active");
    }
  });

  subPanes.forEach(pane => {
    if (pane.id === `subtab-${subtabId}`) {
      pane.classList.add("active");
    } else {
      pane.classList.remove("active");
    }
  });

  // URLハッシュ・ローカルストレージ更新
  try {
    localStorage.setItem("ttsbot_active_tab", subtabId);
    if (history.replaceState) {
      history.replaceState(null, null, '#' + subtabId);
    }
  } catch (e) {}

  triggerTabDataLoad(subtabId);
}

function setupTabs() {
  const tabButtons = document.querySelectorAll(".tabs-nav .tab-btn");
  const tabPanes = document.querySelectorAll(".tab-pane");

  tabButtons.forEach(btn => {
    btn.addEventListener("click", () => {
      const tabId = btn.dataset.tab;

      // 権限チェック
      if (!canOpenTab(tabId)) {
        showToast("このタブを閲覧する権限がありません（管理者または指定ロールのみ）", "error");
        return;
      }

      tabButtons.forEach(b => b.classList.remove("active"));
      tabPanes.forEach(p => p.classList.remove("active"));

      btn.classList.add("active");
      const targetPane = document.getElementById(`tab-${tabId}`);
      if (targetPane) targetPane.classList.add("active");

      // サブタブがある場合、現在アクティブなサブタブまたはデフォルトサブタブをロード
      if (SUBTAB_MAPPING[tabId] && SUBTAB_MAPPING[tabId].subtab) {
        let activeSubBtn = targetPane ? targetPane.querySelector(".sub-tab-btn.active") : null;
        let subtabId = activeSubBtn ? activeSubBtn.dataset.subtab : SUBTAB_MAPPING[tabId].subtab;
        switchSubtab(tabId, subtabId);
      } else {
        try {
          localStorage.setItem("ttsbot_active_tab", tabId);
          if (history.replaceState) {
            history.replaceState(null, null, '#' + tabId);
          }
        } catch (e) {}
        triggerTabDataLoad(tabId);
      }
    });
  });

  // サブタブボタンのクリックリスナー登録
  document.querySelectorAll(".sub-tab-btn").forEach(btn => {
    btn.addEventListener("click", () => {
      const parentPane = btn.closest(".tab-pane");
      if (!parentPane) return;
      const parentTabId = parentPane.id.replace("tab-", "");
      const subtabId = btn.dataset.subtab;
      switchSubtab(parentTabId, subtabId);
    });
  });

  // ページ内の項目へ移動するボタン
  document.querySelectorAll(".page-jump-btn").forEach(btn => {
    btn.addEventListener("click", () => {
      document.getElementById(btn.dataset.jump)?.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  });
}

function restoreActiveTab() {
  const hash = window.location.hash ? window.location.hash.replace('#', '') : null;
  const savedKey = hash || localStorage.getItem("ttsbot_active_tab");
  if (!savedKey || savedKey === "voice") return;

  const mapping = SUBTAB_MAPPING[savedKey] || { parent: savedKey, subtab: null };

  if (!canOpenTab(mapping.parent)) {
    return;
  }

  const parentBtn = document.querySelector(`.tabs-nav .tab-btn[data-tab='${mapping.parent}']`);
  if (parentBtn) {
    parentBtn.click();
    const subBtn = document.querySelector(`#tab-${mapping.parent} .sub-tab-btn[data-subtab='${mapping.subtab}']`);
    // 権限がなくボタンを隠しているページは開かない
    if (subBtn && subBtn.style.display !== "none") {
      switchSubtab(mapping.parent, mapping.subtab);
    }
  }
}

// --- サーバー（ギルド）管理 ---

async function loadGuilds() {
  try {
    const res = await fetch("/api/guilds");
    if (res.status === 401) {
      window.location.reload();
      return;
    }
    const data = await res.json();
    userGuilds = data.guilds || [];

    const selectEl = document.getElementById("guild-select");
    const container = document.getElementById("guild-selector-area");

    if (!selectEl || userGuilds.length === 0) {
      if (container) container.style.display = "none";
      return;
    }

    selectEl.innerHTML = "";
    userGuilds.forEach(g => {
      const opt = document.createElement("option");
      opt.value = g.id;
      opt.textContent = `${g.name} ${g.is_admin ? '👑' : ''}`;
      selectEl.appendChild(opt);
    });

    if (container) container.style.display = "flex";

    // 保存されている前回のギルドIDまたは先頭を採用
    const savedGuildId = localStorage.getItem("ttsbot_selected_guild");
    const targetGuild = userGuilds.find(g => g.id === savedGuildId) || userGuilds[0];

    selectEl.value = targetGuild.id;
    await switchGuild(targetGuild.id);
    restoreActiveTab();
  } catch (e) {
    console.error("Failed to load guilds:", e);
  }
}

async function onGuildChanged(guildId) {
  if (guildId) {
    await switchGuild(guildId);
  }
}

async function switchGuild(guildId) {
  currentGuildId = guildId;
  localStorage.setItem("ttsbot_selected_guild", guildId);

  const guild = userGuilds.find(g => g.id === guildId);
  if (guild) {
    currentGuildPerms = {
      is_admin: !!guild.is_admin,
      has_role: !!guild.has_role
    };
  }

  // 権限に応じたUI表示更新
  updatePermissionsUI();

  // サーバー別データの読み込み
  if (typeof selectedDictWords !== "undefined") selectedDictWords.clear();
  if (typeof selectedNgWords !== "undefined") selectedNgWords.clear();
  loadDictionary(currentGuildId);
  if (typeof loadEnglishDict === "function") loadEnglishDict();
  if (typeof loadCommonDict === "function") loadCommonDict();
  loadNgWords(currentGuildId);
  loadSoundEffects();
  loadUserProfile(currentGuildId);
  loadVoices();
  Promise.all([loadCustomVoices(), loadVoiceSharePolicy()]).then(updateServerVoicesNotice);
  if (typeof window.loadMyVoiceCloneShares === "function") window.loadMyVoiceCloneShares();
  loadSyncSourceGuilds();
  await Promise.all([
    loadGuildRoles(currentGuildId),
    loadGuildChannels(currentGuildId)
  ]);

  const isSystemAdmin = Boolean(window.APP_USER_DATA && window.APP_USER_DATA.is_admin);
  const hasAccess = currentGuildPerms.has_role || currentGuildPerms.is_admin || isSystemAdmin;
  if (hasAccess) {
    await loadBotConfig(currentGuildId);
    loadStats(currentGuildId);
    if (isSystemAdmin) {
      loadCacheExplorerFiles();
    }
    loadCacheStatsSummary();
    checkModelsStatus();
    loadMemberVoices(currentGuildId);
    const webhookPane = document.getElementById("subtab-webhooks");
    if (webhookPane && webhookPane.classList.contains("active")) {
      _webhookHideToken();
      if (document.getElementById("webhook-edit-id").value) cancelWebhookEdit();
      loadWebhooks(currentGuildId);
    }
    if (isSubtabVisible("system") || isSubtabVisible("workers")) {
      startSystemMetricsPolling();
    }
  }
}

function updatePermissionsUI() {
  const btnServer = document.getElementById("tab-btn-server");
  const btnInfra = document.getElementById("tab-btn-infrastructure");
  const btnConfig = document.getElementById("tab-btn-config");
  const btnSystem = document.getElementById("tab-btn-system");
  const btnMemberVoices = document.getElementById("tab-btn-member-voices");
  const cardConfigForbidden = document.getElementById("config-forbidden-card");
  const cardConfigForm = document.getElementById("config-form-card");
  const cardConfigStandby = document.getElementById("config-standby-card");
  const cardSystemForbidden = document.getElementById("system-forbidden-card");
  const areaSystemContent = document.getElementById("system-content-area");
  const cardMemberVoicesForbidden = document.getElementById("member-voices-forbidden-card");
  const areaMemberVoicesContent = document.getElementById("member-voices-content-area");
  const btnWebhooks = document.getElementById("tab-btn-webhooks");
  const cardWebhooksForbidden = document.getElementById("webhooks-forbidden-card");
  const areaWebhooksContent = document.getElementById("webhooks-content-area");

  const btnBots = document.getElementById("tab-btn-bots");
  const btnCreds = document.getElementById("tab-btn-credentials");
  const btnVcAdmin = document.getElementById("tab-btn-voice-clone");

  const isSystemAdmin = Boolean(window.APP_USER_DATA && window.APP_USER_DATA.is_admin);
  const hasGuildAccess = Boolean(currentGuildPerms.has_role || currentGuildPerms.is_admin || isSystemAdmin);

  if (btnServer) {
    btnServer.style.display = hasGuildAccess ? "inline-block" : "none";
  }
  if (btnInfra) {
    btnInfra.style.display = isSystemAdmin ? "inline-block" : "none";
  }

  if (btnBots) {
    btnBots.style.display = isSystemAdmin ? "inline-block" : "none";
  }
  if (btnCreds) {
    btnCreds.style.display = isSystemAdmin ? "inline-block" : "none";
  }
  if (btnVcAdmin) {
    btnVcAdmin.style.display = isSystemAdmin ? "inline-block" : "none";
  }

  if (btnMemberVoices) {
    btnMemberVoices.style.display = hasGuildAccess ? "inline-block" : "none";
  }
  if (cardMemberVoicesForbidden && areaMemberVoicesContent) {
    cardMemberVoicesForbidden.style.display = hasGuildAccess ? "none" : "block";
    areaMemberVoicesContent.style.display = hasGuildAccess ? "block" : "none";
  }
  // カスタム音声と共有の許可を操作できるのはサーバー管理者だけ (管理ロールでは操作できない)
  const btnServerVoices = document.getElementById("tab-btn-server-voices");
  const canManageVoices = Boolean(currentGuildPerms.is_admin || isSystemAdmin);
  if (btnServerVoices) {
    btnServerVoices.style.display = canManageVoices ? "inline-flex" : "none";
    if (!canManageVoices && isSubtabVisible("server-voices")) switchSubtab("server", "config");
  }
  if (btnWebhooks) {
    btnWebhooks.style.display = hasGuildAccess ? "inline-block" : "none";
  }
  if (cardWebhooksForbidden && areaWebhooksContent) {
    cardWebhooksForbidden.style.display = hasGuildAccess ? "none" : "block";
    areaWebhooksContent.style.display = hasGuildAccess ? "block" : "none";
  }

  if (btnConfig) {
    btnConfig.style.display = hasGuildAccess ? "inline-block" : "none";
  }
  if (btnSystem) {
    btnSystem.style.display = isSystemAdmin ? "inline-block" : "none";
  }

  if (cardConfigForbidden && cardConfigForm) {
    cardConfigForbidden.style.display = hasGuildAccess ? "none" : "block";
    cardConfigForm.style.display = hasGuildAccess ? "block" : "none";
  }

  if (cardConfigStandby) {
    cardConfigStandby.style.display = isSystemAdmin ? "block" : "none";
  }
  if (isSystemAdmin) {
    updateStandbyOneliner();
    updateClusterWorkerOneliner();
  }

  if (cardSystemForbidden && areaSystemContent) {
    cardSystemForbidden.style.display = isSystemAdmin ? "none" : "block";
    areaSystemContent.style.display = isSystemAdmin ? "block" : "none";
  }

  const ngRegCard = document.getElementById("ng-register-card");
  const ngSelectAll = document.getElementById("ng-select-all");
  if (ngRegCard) ngRegCard.style.display = hasGuildAccess ? "block" : "none";
  if (ngSelectAll) ngSelectAll.style.display = hasGuildAccess ? "inline-block" : "none";
  const btnResetLat = document.getElementById("btn-reset-latency");
  if (btnResetLat) btnResetLat.style.display = isSystemAdmin ? "inline-block" : "none";
  const incPanel = document.getElementById("latency-incidents-panel");
  if (incPanel) incPanel.style.display = isSystemAdmin ? "block" : "none";
  if (Array.isArray(currentFilteredNgWords) && document.getElementById("ng-table-body")) {
    renderNgTable(currentFilteredNgWords);
  }

  // 管理者専用コントロール
  const adminBadge = document.getElementById("role-admin-badge");
  const roleSelect = document.getElementById("cfg-admin-role");
  if (adminBadge) adminBadge.style.display = (currentGuildPerms.is_admin || isSystemAdmin) ? "inline-block" : "none";
  if (roleSelect) roleSelect.disabled = !(currentGuildPerms.is_admin || isSystemAdmin);

  // 権限がないのにアクセス制限タブを開いている場合はマイ音声タブに遷移
  const activeTabBtn = document.querySelector(".tab-btn.active");
  if (activeTabBtn) {
    const tabName = activeTabBtn.dataset.tab;
    const isInfraTab = (tabName === "system" || tabName === "bots" || tabName === "credentials" || tabName === "infrastructure");
    const isGuildTab = (tabName === "config" || tabName === "member-voices" || tabName === "webhooks" || tabName === "server");
    if ((isInfraTab && !isSystemAdmin) || (isGuildTab && !hasGuildAccess)) {
      const voiceBtn = document.querySelector(".tab-btn[data-tab='voice']");
      if (voiceBtn) voiceBtn.click();
    }
  }
}

// --- ユーザー設定と話者一覧の読み込み ---

async function loadUserProfile(guildId = null) {
  try {
    const targetGid = guildId || currentGuildId;
    const url = targetGid ? `/api/me?guild_id=${targetGid}` : "/api/me";
    const res = await fetch(url);
    if (res.status === 401) {
      window.location.reload();
      return;
    }
    const data = await res.json();
    currentVoiceSettings = data.voice;
    currentSelectedSpeakerId = currentVoiceSettings ? currentVoiceSettings.speaker_id : "nanami";
    currentUserName = data.user.global_name || data.user.username;

    // ヘッダーのユーザー情報更新
    document.getElementById("user-display-name").textContent = currentUserName;
    if (data.user.avatar_url) {
      document.getElementById("user-avatar-img").src = data.user.avatar_url;
    }

    // 同期バナーの対象サーバー名バッジを更新
    const syncBadge = document.getElementById("sync-target-guild-badge");
    if (syncBadge) {
      const currentG = userGuilds.find(g => g.id === targetGid);
      syncBadge.textContent = `対象: ${currentG ? currentG.name : '全サーバー共通'}`;
    }

    // スライダー等の初期化
    initVoiceControls(currentVoiceSettings);
  } catch (e) {
    console.error("Failed to load user profile:", e);
  }
}

let currentProviderFilter = 'all';
let currentVoiceSearchQuery = '';

let voicesRequestSeq = 0;

async function loadVoices() {
  const seq = ++voicesRequestSeq;
  try {
    const query = currentGuildId ? `?guild_id=${encodeURIComponent(currentGuildId)}` : "";
    const res = await fetch("/api/voices" + query);
    const data = await res.json();
    if (seq !== voicesRequestSeq) return; // サーバー切り替え後に届いた古い応答
    availableVoices = data.voices || [];
    renderVoiceChips();
    if (currentVoiceSettings) {
      initVoiceControls(currentVoiceSettings);
    } else if (availableVoices.length > 0 && !currentSelectedSpeakerId) {
      selectVoiceDetail(availableVoices[0].id, false);
    }
  } catch (e) {
    console.error("Failed to load voices:", e);
  }
}

let currentGenderFilter = "all";
let currentDetailPitch = 0;
let currentDetailSpeed = 1.0;
let currentDetailVolume = 80;
let currentDetailStrip = true;

function filterVoiceGender(gender) {
  currentGenderFilter = gender;
  document.querySelectorAll(".gender-tab-btn").forEach(btn => {
    btn.classList.toggle("active", btn.dataset.gender === gender);
  });
  renderVoiceChips();
}

function filterVoiceProvider(provider) {
  currentProviderFilter = provider;
  document.querySelectorAll(".voice-tab-btn").forEach(btn => {
    btn.classList.toggle("active", btn.dataset.provider === provider);
  });
  renderVoiceChips();
}

function onVoiceSearchInput(query) {
  currentVoiceSearchQuery = (query || "").trim().toLowerCase();
  renderVoiceChips();
}

function renderVoiceChips() {
  const container = document.getElementById("speakers-container");
  if (!container) return;
  container.innerHTML = "";

  // プロバイダー別件数カウント
  const counts = { all: availableVoices.length, azure: 0, google: 0, voicevox: 0, sharevox: 0, coeiroink: 0, edge: 0, openjtalk: 0 };
  availableVoices.forEach(v => {
    if (counts[v.provider] !== undefined) counts[v.provider]++;
  });

  // タブボタンのカウント更新
  document.querySelectorAll(".voice-tab-btn").forEach(btn => {
    const p = btn.dataset.provider;
    if (p === 'all') btn.textContent = `すべて (${counts.all})`;
    if (p === 'edge') btn.textContent = `Edge (${counts.edge})`;
    if (p === 'azure') btn.textContent = `Azure (${counts.azure})`;
    if (p === 'google') btn.textContent = `Google (${counts.google})`;
    if (p === 'voicevox') btn.textContent = `VOICEVOX (${counts.voicevox})`;
    if (p === 'sharevox') btn.textContent = `SHAREVOX (${counts.sharevox})`;
    if (p === 'coeiroink') btn.textContent = `COEIROINK (${counts.coeiroink})`;
    if (p === 'openjtalk') btn.textContent = `OpenJTalk (${counts.openjtalk || 0})`;
  });

  // フィルタリング処理 (プロバイダー x 性別 x 検索キーワード)
  const filtered = availableVoices.filter(voice => {
    // 1. プロバイダーフィルター
    if (currentProviderFilter !== 'all' && voice.provider !== currentProviderFilter) {
      return false;
    }
    // 2. 性別フィルター
    if (currentGenderFilter !== 'all') {
      const g = voice.gender || 'neutral';
      if (currentGenderFilter === 'female' && g !== 'female') return false;
      if (currentGenderFilter === 'male' && g !== 'male') return false;
      if (currentGenderFilter === 'neutral' && (g === 'female' || g === 'male')) return false;
    }
    // 3. 検索キーワードフィルター
    if (currentVoiceSearchQuery) {
      const matchName = (voice.name || "").toLowerCase().includes(currentVoiceSearchQuery);
      const matchDesc = (voice.description || "").toLowerCase().includes(currentVoiceSearchQuery);
      const matchId = (voice.id || "").toLowerCase().includes(currentVoiceSearchQuery);
      if (!matchName && !matchDesc && !matchId) {
        return false;
      }
    }
    return true;
  });

  // 件数バッジ更新
  const countBadge = document.getElementById("voice-count-badge");
  if (countBadge) {
    countBadge.textContent = `${filtered.length} / 全${availableVoices.length}モデル`;
  }

  if (filtered.length === 0) {
    container.innerHTML = `
      <div style="grid-column: 1 / -1; text-align: center; padding: 32px 16px; color: var(--text-dim); font-size: 13px;">
        🔍 条件に一致するモデルが見つかりませんでした。<br>
        <span style="font-size:12px;">別のキーワードで検索するか、フィルター条件を切り替えてください。</span>
      </div>
    `;
    return;
  }

  const savedSpeakerId = currentVoiceSettings ? currentVoiceSettings.speaker_id : "nanami";
  if (!currentSelectedSpeakerId) {
    currentSelectedSpeakerId = savedSpeakerId;
  }

  filtered.forEach(voice => {
    const isSaved = (voice.id === savedSpeakerId);
    const isSelected = (voice.id === currentSelectedSpeakerId);
    
    // 性別アイコン
    const genderIcon = voice.gender === 'female' ? '👧' : (voice.gender === 'male' ? '👦' : '🤖');

    // スタイル名とキャラ名の分離（例: "四国めたん (ノーマル)" または "四国めたん"）
    let displayName = voice.name || voice.id;
    let styleText = "";
    if (displayName.includes("(") && displayName.endsWith(")")) {
      const idx = displayName.lastIndexOf("(");
      styleText = displayName.substring(idx);
      displayName = displayName.substring(0, idx).trim();
    }
    // 狭い枠で名前が切れないよう短くする（合成音声の表記は詳細パネルとツールチップに出る）
    if (voice.is_clone) styleText = styleText.replace("・合成音声", "");

    const chip = document.createElement("div");
    chip.className = `voice-chip ${isSaved ? 'saved-active' : ''} ${isSelected ? 'selected' : ''}`.trim();
    chip.dataset.id = voice.id;
    chip.title = `${voice.name} (${voice.provider})`;

    chip.innerHTML = `
      <div class="voice-chip-name">
        <span style="font-size:13px;">${genderIcon}</span>
        <span>${escapeHtml(displayName)}</span>
      </div>
      <div style="display:flex;align-items:center;gap:4px;">
        ${styleText ? `<span class="voice-chip-style">${escapeHtml(styleText)}</span>` : ''}
        ${isSaved ? '<span style="background:#23a55a;color:white;font-size:9px;padding:1px 4px;border-radius:3px;font-weight:700;">設定中</span>' : ''}
      </div>
    `;

    chip.addEventListener("click", () => {
      selectVoiceDetail(voice.id, false);
    });

    container.appendChild(chip);
  });

  // 初回または再描画時に右側詳細パネルを更新
  if (currentSelectedSpeakerId) {
    selectVoiceDetail(currentSelectedSpeakerId, false);
  }
}

function selectVoiceDetail(speakerId, scroll=false) {
  if (!speakerId) return;
  const isChanged = (currentSelectedSpeakerId !== speakerId);
  currentSelectedSpeakerId = speakerId;
  const savedSpeakerId = currentVoiceSettings ? currentVoiceSettings.speaker_id : "nanami";
  const isSaved = (speakerId === savedSpeakerId);

  // 別モデルを選択した時は、試聴キャッシュ（0% / 1.0x / 80%）が最速で効くように初期化
  // (現在保存中のモデルであれば、本人が設定・保存したピッチ・速度・音量を復元)
  if (isChanged) {
    if (isSaved && currentVoiceSettings) {
      currentDetailPitch = parseInt(currentVoiceSettings.pitch ? currentVoiceSettings.pitch.replace(/[%+]/g, "") : "0") || 0;
      currentDetailSpeed = parseFloat(currentVoiceSettings.speed) || 1.0;
      currentDetailVolume = (currentVoiceSettings.volume !== undefined && currentVoiceSettings.volume !== null) ? Math.round(parseFloat(currentVoiceSettings.volume) * 100) : 80;
    } else {
      currentDetailPitch = 0;
      currentDetailSpeed = 1.0;
      currentDetailVolume = 80;
    }
  } else if (isSaved && currentVoiceSettings) {
    if (currentVoiceSettings.volume !== undefined && currentVoiceSettings.volume !== null) {
      currentDetailVolume = Math.round(parseFloat(currentVoiceSettings.volume) * 100);
    }
  }

  // チップの選択状態を更新
  document.querySelectorAll(".voice-chip").forEach(c => {
    const isThis = (c.dataset.id === speakerId);
    c.classList.toggle("selected", isThis);
    if (isThis && scroll) {
      c.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }
  });

  const voice = availableVoices.find(v => v.id === speakerId);
  const detailContainer = document.getElementById("voice-detail-container");
  if (!voice || !detailContainer) return;

  // プロバイダーバッジ情報
  const providerColors = {
    voice_clone: { bg: '#8b5cf6', label: 'マイボイス (合成音声)' },
    voicevox: { bg: '#23a55a', label: 'VOICEVOX' },
    sharevox: { bg: '#f59e0b', label: 'SHAREVOX' },
    coeiroink: { bg: '#ec4899', label: 'COEIROINK' },
    openjtalk: { bg: '#0ea5e9', label: 'OpenJTalk' },
    google: { bg: '#ea4335', label: 'Google Cloud' },
    edge: { bg: '#00a4ef', label: 'Edge (無料)' },
    azure: { bg: '#0078d4', label: 'Azure Speech' }
  };
  const pInfo = (voice.is_custom ? { bg: '#0f766e', label: 'カスタム音声 (合成音声)' }
    : voice.is_shared_clone ? { bg: '#8b5cf6', label: '共有マイボイス (合成音声)' }
    : providerColors[voice.provider]) || { bg: '#5865f2', label: voice.provider };

  const genderLabel = voice.gender === 'female' ? '👧 女性ボイス' : (voice.gender === 'male' ? '👦 男性ボイス' : '🤖 中性/キャラクター');
  const genderClass = voice.gender === 'female' ? 'gender-female' : (voice.gender === 'male' ? 'gender-male' : 'gender-neutral');

  // 規約リンクの検索
  const termEntry = voice.is_clone ? null : CHARACTER_TERMS_DATA.find(t => voice.name.includes(t.name.split(" ")[0]));
  const termUrl = termEntry ? termEntry.url : null;

  detailContainer.innerHTML = `
    <div style="margin-bottom:14px;display:flex;justify-content:space-between;align-items:flex-start;gap:12px;">
      <div>
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:4px;">
          <span class="badge" style="background:${pInfo.bg};color:white;font-weight:700;font-size:11px;">${pInfo.label}</span>
          <span class="speaker-gender-badge ${genderClass}" style="font-size:11px;padding:2px 8px;">${genderLabel}</span>
          ${isSaved ? '<span class="badge" style="background:#23a55a;color:white;font-weight:700;font-size:11px;">現在設定中</span>' : ''}
        </div>
        <h3 style="font-size:18px;font-weight:700;margin:0;color:var(--text-main);">${escapeHtml(voice.name)}</h3>
      </div>
      <div style="width:48px;height:48px;border-radius:50%;background:rgba(255,255,255,0.06);display:flex;align-items:center;justify-content:center;font-size:24px;flex-shrink:0;">
        ${voice.gender === 'female' ? '👧' : (voice.gender === 'male' ? '👦' : '🎙️')}
      </div>
    </div>

    <div style="font-size:13px;color:var(--text-muted);line-height:1.5;margin-bottom:14px;background:rgba(0,0,0,0.2);padding:10px 12px;border-radius:6px;">
      ${escapeHtml(voice.description || '特徴的な表現力を持つ音声モデルです。')}
      ${termUrl ? `<div style="margin-top:6px;"><a href="${termUrl}" target="_blank" rel="noopener" style="color:var(--accent);font-size:11px;text-decoration:none;">利用規約・クレジット表記を確認 ↗</a></div>` : ''}
    </div>

    <!-- 試聴エリア -->
    <div style="background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.08);border-radius:8px;padding:12px;margin-bottom:16px;">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
        <label class="form-label" style="font-size:12px;margin:0;">この声質でテスト試聴</label>
        <span style="font-size:10px;color:#23a55a;font-weight:600;">⚡ 0% / 1.0x は即時再生</span>
      </div>
      <div style="display:flex;gap:6px;">
        <input type="text" id="preview-text-input" class="form-input" style="font-size:12px;padding:6px 10px;" value="こんにちは！超低遅延で自然な音声をお届けします。" placeholder="試聴テキスト..." ${voice.is_clone ? 'readonly title="この声の試聴では、決まった文だけを再生できます"' : ''}>
        <button type="button" id="preview-btn" class="btn btn-secondary btn-sm" onclick="testPreviewAudio()" style="white-space:nowrap;padding:6px 12px;font-size:12px;">試聴 🔊</button>
      </div>
    </div>

    <!-- パラメーター調整 -->
    <div style="display:flex;flex-direction:column;gap:12px;margin-bottom:16px;">
      <!-- 音量 -->
      <div>
        <div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:4px;">
          <span style="font-weight:600;">🔊 読み上げ音量</span>
          <span id="volume-val" class="badge" style="background:var(--primary);color:white;font-size:11px;">${currentDetailVolume}%</span>
        </div>
        <input type="range" id="volume-slider" class="slider" min="0" max="200" step="5" value="${currentDetailVolume}" oninput="updateVolumeVal(this.value)">
        <div style="display:flex;gap:4px;margin-top:4px;">
          <button type="button" class="btn btn-secondary btn-sm" onclick="setVolumePreset(50)" style="padding:1px 6px;font-size:10px;">50%</button>
          <button type="button" class="btn btn-primary btn-sm" onclick="setVolumePreset(80)" style="padding:1px 6px;font-size:10px;">80% (標準)</button>
          <button type="button" class="btn btn-secondary btn-sm" onclick="setVolumePreset(100)" style="padding:1px 6px;font-size:10px;">100%</button>
          <button type="button" class="btn btn-secondary btn-sm" onclick="setVolumePreset(150)" style="padding:1px 6px;font-size:10px;">150%</button>
        </div>
      </div>

      <!-- 速度 -->
      <div>
        <div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:4px;">
          <span style="font-weight:600;">読み上げ速度</span>
          <span id="speed-val" class="form-val-badge" style="font-size:11px;">${Number(currentDetailSpeed).toFixed(2)}x</span>
        </div>
        <input type="range" id="speed-slider" class="slider" min="0.6" max="1.8" step="0.05" value="${currentDetailSpeed}" oninput="updateSpeedVal(this.value)">
      </div>

      <!-- ピッチ -->
      <div>
        <div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:4px;">
          <span style="font-weight:600;">声の高さ (ピッチ)</span>
          <span id="pitch-val" class="form-val-badge" style="font-size:11px;">${currentDetailPitch > 0 ? '+' : ''}${currentDetailPitch}%</span>
        </div>
        <input type="range" id="pitch-slider" class="slider" min="-25" max="25" value="${currentDetailPitch}" oninput="updatePitchVal(this.value)">
      </div>

      <!-- リセットボタン -->
      <div style="display:flex;justify-content:flex-end;">
        <button type="button" class="btn btn-secondary btn-sm" onclick="resetPitchSpeedDefault()" style="font-size:11px;padding:3px 10px;color:var(--text-muted);">
          ↺ ピッチ・速度を初期値（最速キャッシュ）に戻す
        </button>
      </div>
    </div>

    <!-- テンション (本人のマイボイスのときだけ JS で表示) -->
    <div id="clone-tension-box" style="display:none;margin-bottom:16px;"></div>

    <!-- 括弧除去チェック -->
    <div style="margin-bottom:18px;padding:8px 10px;background:rgba(255,255,255,0.02);border-radius:6px;">
      <label style="display:flex;align-items:center;gap:8px;font-size:12px;cursor:pointer;">
        <input type="checkbox" id="strip-brackets-checkbox" ${currentDetailStrip ? 'checked' : ''} onchange="currentDetailStrip = this.checked;" style="accent-color:var(--primary);width:15px;height:15px;">
        <span>表示名の括弧【】や（）を除去して読み上げる</span>
      </label>
    </div>

    <!-- 保存ボタン -->
    <button type="button" id="save-voice-btn" class="btn btn-primary" onclick="saveVoiceSettings()" style="width:100%;padding:12px;font-size:14px;font-weight:700;">
      ★ この声質を保存する
    </button>
  `;
  if (voice.is_clone && !voice.is_shared_clone && !voice.is_custom) loadCloneTension(speakerId);
}

// 本人のマイボイスを選択中のときだけ、テンション設定を表示する (Irodori エンジン稼働中のみ操作可)
async function loadCloneTension(speakerId) {
  try {
    const res = await fetch("/api/me/voice_clone/tension", { credentials: "same-origin" });
    if (!res.ok) return;
    const data = await res.json();
    const box = document.getElementById("clone-tension-box");
    if (!box || currentSelectedSpeakerId !== speakerId) return;

    const label = document.createElement("label");
    label.htmlFor = "clone-tension-select";
    label.style.cssText = "display:block;font-size:12px;font-weight:600;margin-bottom:4px;";
    label.textContent = "🎭 テンション";

    const select = document.createElement("select");
    select.id = "clone-tension-select";
    select.className = "form-input";
    select.style.cssText = "font-size:13px;padding:6px 10px;";
    (data.options || []).forEach((o) => {
      const opt = document.createElement("option");
      opt.value = o.id;
      opt.textContent = o.label;
      select.appendChild(opt);
    });
    select.value = data.tension;
    select.disabled = !data.supported;

    const note = document.createElement("div");
    note.style.cssText = "font-size:11px;color:var(--text-muted);margin-top:4px;";
    note.textContent = data.supported
      ? "選ぶとすぐに保存され、試聴にも反映されます。自動では「！」や言葉から話し方を選びます。投稿に「（小声）」「（叫び）」「（泣）」などと書くと、その部分だけ話し方を変えられます。"
      : "Irodori エンジンが動いているときだけ使えます。";

    let saved = data.tension;
    select.onchange = async () => {
      const next = select.value;
      select.disabled = true;
      try {
        const r = await fetch("/api/me/voice_clone/tension", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ tension: next }),
        });
        const body = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(body.error || "更新に失敗しました");
        saved = next;
        showToast("テンションを「" + select.selectedOptions[0].textContent + "」にしました", "success");
      } catch (e) {
        select.value = saved;
        showToast(e.message || "更新に失敗しました", "error");
      } finally {
        select.disabled = false;
      }
    };
    box.replaceChildren(label, select, note);
    box.style.display = "";
  } catch (e) {
    console.debug("Failed to load clone tension:", e);
  }
}

function updateVolumeVal(val) {
  currentDetailVolume = parseInt(val) || 80;
  const el = document.getElementById("volume-val");
  if (el) el.textContent = `${currentDetailVolume}%`;
}

function updateSpeedVal(val) {
  currentDetailSpeed = parseFloat(val) || 1.0;
  const el = document.getElementById("speed-val");
  if (el) el.textContent = `${Number(currentDetailSpeed).toFixed(2)}x`;
}

function updatePitchVal(val) {
  currentDetailPitch = parseInt(val) || 0;
  const el = document.getElementById("pitch-val");
  if (el) el.textContent = `${currentDetailPitch > 0 ? '+' : ''}${currentDetailPitch}%`;
}

function resetPitchSpeedDefault() {
  currentDetailPitch = 0;
  currentDetailSpeed = 1.0;
  currentDetailVolume = 80;
  const pitchSlider = document.getElementById("pitch-slider");
  if (pitchSlider) pitchSlider.value = "0";
  const speedSlider = document.getElementById("speed-slider");
  if (speedSlider) speedSlider.value = "1.0";
  const volumeSlider = document.getElementById("volume-slider");
  if (volumeSlider) volumeSlider.value = "80";
  updatePitchVal(0);
  updateSpeedVal(1.0);
  updateVolumeVal(80);
}

function selectVoiceCard(speakerId) {
  selectVoiceDetail(speakerId, true);
}

function initVoiceControls(settings) {
  if (!settings) return;

  // 設定値を内部状態変数に同期
  if (settings.pitch) {
    currentDetailPitch = parseInt(settings.pitch.replace(/[%+]/g, "")) || 0;
  }
  if (settings.speed) {
    currentDetailSpeed = parseFloat(settings.speed) || 1.0;
  }
  if (settings.volume !== undefined) {
    currentDetailVolume = Math.round(parseFloat(settings.volume) * 100);
  }
  if (settings.strip_name_brackets !== undefined) {
    currentDetailStrip = !!settings.strip_name_brackets;
  }
  if (settings.speaker_id) {
    currentSelectedSpeakerId = settings.speaker_id;
  }

  // DOM要素が存在する場合のみ安全に値をセット
  const pitchSlider = document.getElementById("pitch-slider");
  const pitchVal = document.getElementById("pitch-val");
  if (pitchSlider) {
    pitchSlider.value = currentDetailPitch;
  }
  if (pitchVal) {
    pitchVal.textContent = (currentDetailPitch >= 0 ? `+${currentDetailPitch}` : currentDetailPitch) + "%";
  }

  const speedSlider = document.getElementById("speed-slider");
  const speedVal = document.getElementById("speed-val");
  if (speedSlider) {
    speedSlider.value = currentDetailSpeed;
  }
  if (speedVal) {
    speedVal.textContent = Number(currentDetailSpeed).toFixed(2) + "x";
  }

  const volumeSlider = document.getElementById("volume-slider");
  const volumeVal = document.getElementById("volume-val");
  if (volumeSlider) {
    volumeSlider.value = currentDetailVolume;
  }
  if (volumeVal) {
    volumeVal.textContent = currentDetailVolume + "%";
  }

  const stripCheckbox = document.getElementById("strip-brackets-checkbox");
  if (stripCheckbox) {
    stripCheckbox.checked = currentDetailStrip;
  }

  // 話者一覧が既にロードされていれば、詳細パネルを描画
  if (availableVoices && availableVoices.length > 0 && currentSelectedSpeakerId) {
    selectVoiceDetail(currentSelectedSpeakerId, false);
  }
}

// 音量プリセット設定
function setVolumePreset(val) {
  const slider = document.getElementById("volume-slider");
  const valEl = document.getElementById("volume-val");
  if (slider) slider.value = val;
  if (valEl) valEl.textContent = val + "%";
}
window.setVolumePreset = setVolumePreset;

// 個人設定の保存
async function saveVoiceSettings() {
  const speakerId = currentSelectedSpeakerId || (document.querySelector(".voice-chip.selected")?.dataset.id);
  if (!speakerId) {
    showToast("話者を選択してください。", "error");
    return;
  }

  const pitchSlider = document.getElementById("pitch-slider");
  const speedSlider = document.getElementById("speed-slider");
  const volumeSlider = document.getElementById("volume-slider");
  const stripCheckbox = document.getElementById("strip-brackets-checkbox");

  const pitch = pitchSlider ? ((parseInt(pitchSlider.value) >= 0 ? `+${pitchSlider.value}` : pitchSlider.value) + "%") : "+0%";
  const speed = speedSlider ? parseFloat(speedSlider.value) : 1.0;
  const volume = volumeSlider ? parseFloat(volumeSlider.value) / 100.0 : 0.8;
  const stripNameBrackets = stripCheckbox ? stripCheckbox.checked : true;

  const saveBtn = document.getElementById("save-voice-btn");
  if (saveBtn) {
    saveBtn.disabled = true;
    saveBtn.textContent = "保存中...";
  }

  try {
    const res = await fetch("/api/me/voice", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        speaker_id: speakerId,
        pitch: pitch,
        speed: speed,
        volume: volume,
        strip_name_brackets: stripNameBrackets,
        guild_id: currentGuildId
      })
    });
    const data = await res.json();
    if (res.ok) {
      showToast("音声設定を正常に保存しました！", "success");
      currentVoiceSettings = data.voice;
      currentSelectedSpeakerId = currentVoiceSettings.speaker_id;
      if (currentVoiceSettings.volume !== undefined && currentVoiceSettings.volume !== null) {
        currentDetailVolume = Math.round(parseFloat(currentVoiceSettings.volume) * 100);
      }
      loadSyncSourceGuilds();
      renderVoiceChips();
      selectVoiceDetail(currentSelectedSpeakerId, false);
    } else {
      showToast(data.error || "保存に失敗しました", "error");
    }
  } catch (e) {
    showToast("通信エラーが発生しました", "error");
  } finally {
    if (saveBtn) {
      saveBtn.disabled = false;
      saveBtn.textContent = "★ この声質を保存する";
    }
  }
}

// サーバー間同期用: 同期元サーバー一覧の読み込み
async function loadSyncSourceGuilds() {
  try {
    const res = await fetch("/api/me/voices_by_guild");
    if (!res.ok) return;
    const data = await res.json();
    const selectEl = document.getElementById("sync-source-guild-select");
    if (!selectEl) return;

    selectEl.innerHTML = '<option value="">同期元のサーバーを選択...</option>';
    const guilds = data.guilds || [];
    guilds.forEach(g => {
      // 現在のサーバー以外を選択肢として表示
      if (g.guild_id !== currentGuildId) {
        const opt = document.createElement("option");
        opt.value = g.guild_id;
        const speakerLabel = g.speaker_name ? ` (${g.speaker_name})` : '';
        opt.textContent = `${g.guild_name}${speakerLabel}`;
        selectEl.appendChild(opt);
      }
    });
  } catch (e) {
    console.error("Failed to load sync source guilds:", e);
  }
}

// サーバー間同期の実行
async function syncVoiceFromGuild() {
  const selectEl = document.getElementById("sync-source-guild-select");
  const fromGuildId = selectEl ? selectEl.value : "";
  if (!fromGuildId) {
    showToast("同期元のサーバーを選択してください。", "error");
    return;
  }
  if (!currentGuildId) {
    showToast("同期先のサーバーが選択されていません。", "error");
    return;
  }

  const fromOpt = selectEl.options[selectEl.selectedIndex];
  const fromName = fromOpt ? fromOpt.textContent : "選択したサーバー";
  const currentG = userGuilds.find(g => g.id === currentGuildId);
  const currentName = currentG ? currentG.name : "現在のサーバー";

  if (!confirm(`「${fromName}」の音声設定を、「${currentName}」に同期・反映しますか？`)) {
    return;
  }

  try {
    const res = await fetch("/api/me/sync_voice", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        from_guild_id: fromGuildId,
        to_guild_id: currentGuildId
      })
    });
    const data = await res.json();
    if (res.ok) {
      showToast("音声設定を同期しました！", "success");
      currentVoiceSettings = data.voice;
      initVoiceControls(currentVoiceSettings);
      if (data.voice.speaker_id) {
        selectVoiceCard(data.voice.speaker_id);
      }
      loadSyncSourceGuilds();
    } else {
      showToast(data.error || "設定の同期に失敗しました", "error");
    }
  } catch (e) {
    showToast("通信エラーが発生しました", "error");
  }
}

// ブラウザでの試聴再生
async function testPreviewAudio() {
  const speakerId = currentSelectedSpeakerId || (document.querySelector(".voice-chip.selected")?.dataset.id) || (currentVoiceSettings?.speaker_id || "nanami");
  const pitchSlider = document.getElementById("pitch-slider");
  const speedSlider = document.getElementById("speed-slider");
  const previewInput = document.getElementById("preview-text-input");

  const pitch = (parseInt(pitchSlider.value) >= 0 ? `+${pitchSlider.value}` : pitchSlider.value) + "%";
  const speed = parseFloat(speedSlider.value);
  const text = previewInput.value.trim() || "こんにちは！超低遅延で自然な音声をお届けします。";

  const btn = document.getElementById("preview-btn");
  btn.disabled = true;
  btn.textContent = "生成中...";

  try {
    const res = await fetch("/api/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        text: text,
        speaker_id: speakerId,
        pitch: pitch,
        speed: speed,
        guild_id: currentGuildId
      })
    });

    if (res.ok) {
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      previewAudio.src = url;
      const volumeSlider = document.getElementById("volume-slider");
      if (volumeSlider) {
        previewAudio.volume = Math.max(0.0, Math.min(parseFloat(volumeSlider.value) / 100.0, 1.0));
      }
      previewAudio.play();
      btn.textContent = "再生中 🔊";
      previewAudio.onended = () => {
        btn.disabled = false;
        btn.textContent = "試聴する 🔊";
      };
    } else {
      const err = await res.json();
      showToast(err.error || "音声の生成に失敗しました", "error");
      btn.disabled = false;
      btn.textContent = "試聴する 🔊";
    }
  } catch (e) {
    showToast("音声試聴中に通信エラーが発生しました", "error");
    btn.disabled = false;
    btn.textContent = "試聴する 🔊";
  }
}

// --- 効果音 ---

const SOUND_EFFECT_MODES = [["anywhere", "文の中でも鳴らす"], ["alone", "その言葉だけの投稿で鳴らす"]];
const SOUND_EFFECT_VOLUMES = [25, 50, 75, 100, 125, 150, 200];

async function soundEffectRequest(path = "", options = {}, params = {}) {
  const query = new URLSearchParams({ guild_id: currentGuildId || "", ...params });
  const res = await fetch(`/api/sound_effects${path}?${query}`, {
    credentials: "same-origin",
    ...options,
  });
  if (res.ok) return res;
  const body = await res.json().catch(() => ({}));
  throw new Error(body.error || "通信に失敗しました。時間をおいて試してください。");
}

async function loadSoundEffects() {
  const list = document.getElementById("sound-effect-list");
  if (!list || !currentGuildId) return;
  const guildId = currentGuildId;
  try {
    const data = await (await soundEffectRequest()).json();
    if (guildId !== currentGuildId) return;
    const effects = data.effects || [];
    ["sound-effect-register-card", "sound-library-card"].forEach(id => {
      document.getElementById(id).style.display = data.can_edit ? "block" : "none";
    });
    soundEffectWords = new Set(effects.flatMap(e => e.words.map(w => w.toLowerCase())));
    renderSoundLibrary();
    document.getElementById("sound-effect-count").textContent = `${effects.length}件`;
    const mode = document.getElementById("sound-effect-mode");
    if (!mode.options.length) SOUND_EFFECT_MODES.forEach(([id, label]) => mode.add(new Option(label, id)));
    if (effects.length === 0) {
      const empty = document.createElement("div");
      empty.style.cssText = "font-size:13px;color:var(--text-muted);";
      empty.textContent = "まだ登録がありません。";
      list.replaceChildren(empty);
      return;
    }
    list.replaceChildren(...effects.map(e => buildSoundEffectRow(e, data.can_edit)));
  } catch (e) {
    console.error("Failed to load sound effects:", e);
  }
}

function buildSoundEffectRow(effect, canEdit) {
  const title = effect.words.join("、");
  const row = document.createElement("div");
  row.style.cssText = "display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between;padding:12px 14px;border:1px solid var(--border-color);border-radius:8px;background:rgba(0,0,0,0.2);";

  const info = document.createElement("div");
  info.style.cssText = "flex:1 1 220px;min-width:0;";
  const name = document.createElement("div");
  name.style.cssText = "font-weight:700;font-size:14px;overflow-wrap:anywhere;";
  name.textContent = title;
  const meta = document.createElement("div");
  meta.style.cssText = "font-size:12px;color:var(--text-muted);margin-top:3px;";
  const modeLabel = (SOUND_EFFECT_MODES.find(([id]) => id === effect.match_mode) || ["", ""])[1];
  const notes = [`${effect.duration_sec}秒`, modeLabel];
  if (!effect.enabled) notes.push("停止中");
  if (!effect.available) notes.push("音声ファイルが見つからないため、言葉のまま読み上げます");
  meta.textContent = notes.join("・");
  info.append(name, meta);

  const actions = document.createElement("div");
  actions.style.cssText = "display:flex;flex-wrap:wrap;gap:10px;align-items:center;";
  const button = (label, style, onclick) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = `btn ${style} btn-sm`;
    b.textContent = label;
    b.onclick = onclick;
    return b;
  };

  if (canEdit) {
    const enabledLabel = document.createElement("label");
    enabledLabel.style.cssText = "display:flex;gap:6px;align-items:center;font-size:13px;cursor:pointer;";
    const enabled = document.createElement("input");
    enabled.type = "checkbox";
    enabled.checked = effect.enabled;
    enabled.onchange = () => updateSoundEffect(effect, { enabled: enabled.checked });
    enabledLabel.append(enabled, "使う");

    const select = (label, options, value, onchange) => {
      const s = document.createElement("select");
      s.className = "form-input";
      s.style.cssText = "width:auto;font-size:12px;padding:5px 8px;";
      s.setAttribute("aria-label", `${title} の${label}`);
      options.forEach(([id, text]) => s.add(new Option(text, id)));
      s.value = String(value);
      s.onchange = () => onchange(s.value);
      return s;
    };
    const volumes = [...new Set([...SOUND_EFFECT_VOLUMES, effect.volume])].sort((a, b) => a - b);
    actions.append(
      enabledLabel,
      select("鳴らす条件", SOUND_EFFECT_MODES, effect.match_mode, v => updateSoundEffect(effect, { match_mode: v })),
      select("音量", volumes.map(v => [String(v), `音量 ${v}%`]), effect.volume, v => updateSoundEffect(effect, { volume: Number(v) })),
    );
  }
  const preview = button("試聴", "btn-secondary", () => previewSoundEffect(effect));
  preview.disabled = !effect.available;
  actions.append(preview);
  if (canEdit) {
    actions.append(
      button("言葉を変更", "btn-secondary", () => {
        const next = prompt("言葉（「、」で区切って10個まで）", title);
        if (next !== null && next.trim() && next.trim() !== title) updateSoundEffect(effect, { words: next });
      }),
      button("削除", "btn-danger", async () => {
        if (!confirm(`効果音「${title}」を削除しますか？`)) return;
        try {
          await soundEffectRequest(`/${effect.id}`, { method: "DELETE" });
          showToast(`「${title}」を削除しました`, "success");
        } catch (e) {
          showToast(e.message, "error");
        }
        loadSoundEffects();
      }),
    );
  }
  row.append(info, actions);
  return row;
}

async function updateSoundEffect(effect, changes) {
  try {
    await soundEffectRequest(`/${effect.id}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(changes),
    });
    showToast("効果音の設定を変更しました", "success");
  } catch (e) {
    showToast(e.message, "error");
  }
  await loadSoundEffects();
}

async function previewSoundEffect(effect) {
  try {
    await playSoundEffect(await soundEffectRequest(`/${effect.id}/audio`), effect.volume);
  } catch (e) {
    showToast(e.message, "error");
  }
}

async function playSoundEffect(res, volume) {
  const url = URL.createObjectURL(await res.blob());
  previewAudio.onended = () => URL.revokeObjectURL(url);
  previewAudio.src = url;
  previewAudio.volume = Math.min(1, volume / 200); // 200% まで差がわかるように、半分の音量を基準にする
  await previewAudio.play();
}

async function submitSoundEffect(event) {
  event.preventDefault();
  const file = document.getElementById("sound-effect-file").files[0];
  const words = document.getElementById("sound-effect-words").value.trim();
  if (!file || !words) return;
  if (file.size > 10 * 1024 * 1024) {
    showToast("ファイルは10MB以内にしてください", "error");
    return;
  }
  const body = new FormData(); // サーバーは言葉を先に検証するため、ファイルは最後に入れる
  body.append("words", words);
  body.append("match_mode", document.getElementById("sound-effect-mode").value);
  body.append("file", file);
  const button = document.getElementById("sound-effect-submit");
  button.disabled = true;
  button.textContent = "登録中...";
  try {
    await soundEffectRequest("", { method: "POST", body });
    event.target.reset();
    showToast("効果音を登録しました", "success");
    await loadSoundEffects();
  } catch (e) {
    showToast(e.message, "error");
  } finally {
    button.disabled = false;
    button.textContent = "登録する";
  }
}

// --- 効果音ライブラリ ---

const SOUND_LIBRARY_PAGE = 50;
let soundLibrary = null;
let soundEffectWords = new Set();

async function openSoundLibrary() {
  const browser = document.getElementById("sound-library-browser");
  const button = document.getElementById("sound-library-open");
  if (!browser.hidden) {
    browser.hidden = true;
    button.textContent = "一覧から選ぶ";
    return;
  }
  button.disabled = true;
  button.textContent = "読み込み中...";
  try {
    if (!soundLibrary) {
      soundLibrary = await (await soundEffectRequest("/library")).json();
      const category = document.getElementById("sound-library-category");
      category.replaceChildren(new Option("すべての種類", ""), new Option("おすすめ", "recommended"));
      Object.entries(soundLibrary.categories).forEach(([id, label]) => category.add(new Option(label, id)));
      const source = document.getElementById("sound-library-source");
      source.href = soundLibrary.url;
      source.textContent = `${soundLibrary.name}（${soundLibrary.license}）`;
    }
    browser.hidden = false;
    button.textContent = "一覧を閉じる";
    renderSoundLibrary();
  } catch (e) {
    button.textContent = "一覧から選ぶ";
    showToast(e.message, "error");
  } finally {
    button.disabled = false;
  }
}

function renderSoundLibrary() {
  if (!soundLibrary || document.getElementById("sound-library-browser").hidden) return;
  const query = document.getElementById("sound-library-search").value.trim().toLowerCase();
  const category = document.getElementById("sound-library-category").value;
  const found = soundLibrary.sounds.filter(s =>
    (!category || (category === "recommended" ? s.words.length > 0 : s.category === category))
    && (!query || [s.name, s.id, ...s.tags, ...s.words].some(t => t.toLowerCase().includes(query))));
  const shown = found.slice(0, SOUND_LIBRARY_PAGE);
  document.getElementById("sound-library-count").textContent =
    found.length > shown.length ? `${found.length}件のうち${shown.length}件を表示しています。種類や言葉で絞り込めます。` : `${found.length}件`;
  document.getElementById("sound-library-list").replaceChildren(...shown.map(buildSoundLibraryRow));
}

function buildSoundLibraryRow(sound) {
  const row = document.createElement("div");
  row.style.cssText = "display:flex;flex-wrap:wrap;gap:10px;align-items:center;justify-content:space-between;padding:10px 12px;border:1px solid var(--border-color);border-radius:8px;background:rgba(0,0,0,0.2);";
  const info = document.createElement("div");
  info.style.cssText = "flex:1 1 200px;min-width:0;";
  const name = document.createElement("div");
  name.style.cssText = "font-weight:600;font-size:13px;overflow-wrap:anywhere;";
  name.textContent = sound.name;
  const meta = document.createElement("div");
  meta.style.cssText = "font-size:12px;color:var(--text-muted);margin-top:2px;";
  const notes = [`${sound.duration_sec}秒`, soundLibrary.categories[sound.category] || sound.category];
  if (sound.words.length) notes.push(sound.words.join("、"));
  meta.textContent = notes.join("・");
  info.append(name, meta);

  const actions = document.createElement("div");
  actions.style.cssText = "display:flex;gap:8px;";
  const button = (label, style, onclick) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = `btn ${style} btn-sm`;
    b.textContent = label;
    b.onclick = async () => {
      b.disabled = true;
      try {
        await onclick();
      } catch (e) {
        showToast(e.message, "error");
      } finally {
        b.disabled = false;
      }
    };
    return b;
  };
  actions.append(
    button("試聴", "btn-secondary", async () => {
      await playSoundEffect(await soundEffectRequest("/library/audio", {}, { sound_id: sound.id }), 100);
    }),
    button("追加", "btn-primary", () => addLibrarySound(sound)),
  );
  row.append(info, actions);
  return row;
}

async function addLibrarySound(sound) {
  const candidates = sound.words.filter(w => !soundEffectWords.has(w.toLowerCase()));
  const words = prompt("この音を鳴らす言葉（「、」で区切って10個まで）", candidates.join("、"));
  if (words === null || !words.trim()) return;
  await soundEffectRequest("/library", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ sound_id: sound.id, words, match_mode: sound.match_mode }),
  });
  showToast("効果音を登録しました", "success");
  await loadSoundEffects();
}

async function addRecommendedSounds() {
  if (!confirm("おすすめの効果音をまとめて登録しますか？ 登録した言葉は、読み上げる代わりに音が鳴るようになります。")) return;
  const button = document.getElementById("sound-library-recommended");
  button.disabled = true;
  button.textContent = "取得して登録中...";
  try {
    const r = await (await soundEffectRequest("/library/recommended", { method: "POST" })).json();
    const notes = [`${r.added}件を登録しました`];
    if (r.skipped) notes.push(`登録済みの言葉だけの音 ${r.skipped}件は追加していません`);
    if (r.over_limit) notes.push(`登録数の上限のため ${r.over_limit}件は追加していません`);
    if (r.failed) notes.push(`${r.failed}件は取得できませんでした`);
    showToast(notes.join("。"), r.failed ? "error" : "success");
  } catch (e) {
    showToast(e.message, "error");
  } finally {
    button.disabled = false;
    button.textContent = "おすすめをまとめて追加";
  }
  await loadSoundEffects();
}

// --- NGワード管理 ---

let allNgWords = [];
let currentFilteredNgWords = [];
let selectedNgWords = new Set();

async function loadNgWords(guildId) {
  if (!guildId) return;
  try {
    const res = await fetch(`/api/ng?guild_id=${guildId}`);
    const data = await res.json();
    allNgWords = data.ng_words || [];
    const validSet = new Set(allNgWords);
    selectedNgWords.forEach(w => {
      if (!validSet.has(w)) selectedNgWords.delete(w);
    });
    filterNgWords();
  } catch (e) {
    console.error("Failed to load NG words:", e);
  }
}

function filterNgWords() {
  const query = (document.getElementById("ng-search-input")?.value || "").trim().toLowerCase();
  if (!query) {
    currentFilteredNgWords = [...allNgWords];
  } else {
    currentFilteredNgWords = allNgWords.filter(w => w.toLowerCase().includes(query));
  }
  renderNgTable(currentFilteredNgWords);
}

function renderNgTable(words) {
  const tbody = document.getElementById("ng-table-body");
  const countSpan = document.getElementById("ng-count");
  const selectAllEl = document.getElementById("ng-select-all");
  if (!tbody) return;

  if (countSpan) countSpan.textContent = `${words.length}件`;
  tbody.innerHTML = "";
  updateNgBatchDeleteBtn();

  if (words.length === 0) {
    if (selectAllEl) selectAllEl.checked = false;
    tbody.innerHTML = `<tr><td colspan="3" style="text-align:center;color:var(--text-muted);padding:24px;">登録されているNGワードはありません</td></tr>`;
    return;
  }

  const canManageNg = Boolean(currentGuildPerms.has_role || currentGuildPerms.is_admin || (window.APP_USER_DATA && window.APP_USER_DATA.is_admin));
  let allSelected = true;
  words.forEach(word => {
    const isChecked = selectedNgWords.has(word);
    if (!isChecked) allSelected = false;
    const encodedWord = safeEncodeAttrUri(word);

    const tr = document.createElement("tr");
    if (isChecked && canManageNg) tr.style.background = "rgba(237, 66, 69, 0.08)";
    tr.innerHTML = `
      <td style="text-align:center;">
        ${canManageNg ? `<input type="checkbox" class="ng-word-checkbox" data-word="${encodedWord}" ${isChecked ? "checked" : ""} onchange="onNgWordSelectChange(this)" style="cursor:pointer;">` : ""}
      </td>
      <td style="font-weight:600;color:#ff4757;">🚫 ${escapeHtml(word)}</td>
      <td style="text-align:right;white-space:nowrap;">
        ${canManageNg ? `<button type="button" class="btn btn-danger btn-sm" onclick="deleteNgWord('${encodedWord}')">削除</button>` : ""}
      </td>
    `;
    tbody.appendChild(tr);
  });

  if (selectAllEl) {
    selectAllEl.checked = words.length > 0 && allSelected;
  }
}

function onNgWordSelectChange(cb) {
  const encodedWord = cb.getAttribute("data-word") || "";
  if (!encodedWord) return;
  const word = decodeURIComponent(encodedWord);
  if (cb.checked) {
    selectedNgWords.add(word);
    if (cb.closest("tr")) cb.closest("tr").style.background = "rgba(237, 66, 69, 0.08)";
  } else {
    selectedNgWords.delete(word);
    if (cb.closest("tr")) cb.closest("tr").style.background = "";
  }
  updateNgBatchDeleteBtn();

  const selectAllEl = document.getElementById("ng-select-all");
  if (selectAllEl) {
    const allChecked = currentFilteredNgWords.length > 0 && currentFilteredNgWords.every(w => selectedNgWords.has(w));
    selectAllEl.checked = allChecked;
  }
}

function toggleSelectAllNgWords(checked) {
  currentFilteredNgWords.forEach(word => {
    if (checked) {
      selectedNgWords.add(word);
    } else {
      selectedNgWords.delete(word);
    }
  });
  renderNgTable(currentFilteredNgWords);
}

function updateNgBatchDeleteBtn() {
  const btn = document.getElementById("ng-batch-delete-btn");
  if (!btn) return;
  const count = selectedNgWords.size;
  if (count > 0) {
    btn.style.display = "inline-flex";
    btn.textContent = `🗑️ 選択した ${count}件を削除`;
  } else {
    btn.style.display = "none";
  }
}

async function deleteSelectedNgWords() {
  const count = selectedNgWords.size;
  if (count === 0 || !currentGuildId) return;
  const targetWords = Array.from(selectedNgWords);
  const previewList = targetWords.slice(0, 5).map(w => `・${w}`).join("\n") + (count > 5 ? `\n...他 ${count - 5}件` : "");
  if (!confirm(`選択した ${count} 件のNGワードを一括削除しますか？\n\n${previewList}`)) return;

  try {
    const res = await fetch("/api/ng/delete_batch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ guild_id: currentGuildId, words: targetWords })
    });

    if (res.ok) {
      const data = await res.json();
      selectedNgWords.clear();
      updateNgBatchDeleteBtn();
      showToast(`NGワード ${data.deleted_count ?? count} 件を一括削除しました`, "success");
      await loadNgWords(currentGuildId);
      return;
    }

    // 万一バックエンド一括APIが未反映の場合の個別削除フォールバック
    if (res.status === 404 || res.status === 405) {
      let deleted = 0;
      for (const w of targetWords) {
        const r = await fetch(`/api/ng/${encodeURIComponent(w)}?guild_id=${currentGuildId}`, { method: "DELETE" });
        if (r.ok) deleted++;
      }
      selectedNgWords.clear();
      updateNgBatchDeleteBtn();
      showToast(`NGワード ${deleted} 件を一括削除しました`, "success");
      await loadNgWords(currentGuildId);
      return;
    }

    const err = await res.json().catch(() => ({}));
    showToast(err.error || "NGワードの一括削除に失敗しました", "error");
  } catch (err) {
    console.error("Failed to batch delete NG words:", err);
    showToast("通信エラーが発生しました", "error");
  }
}

async function addNgWord(e) {
  if (e) e.preventDefault();
  const input = document.getElementById("ng-new-word");
  const word = input?.value.trim();
  if (!word || !currentGuildId) return;

  try {
    const res = await fetch("/api/ng", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ guild_id: currentGuildId, word })
    });
    if (res.ok) {
      showToast(`NGワード「${word}」を追加しました 🚫`, "success");
      input.value = "";
      loadNgWords(currentGuildId);
    } else {
      const err = await res.json();
      showToast(err.error || "NGワードの追加に失敗しました", "error");
    }
  } catch (err) {
    console.error("Failed to add NG word:", err);
    showToast("通信エラーが発生しました", "error");
  }
}

async function deleteNgWord(encodedWord) {
  const word = decodeURIComponent(encodedWord);
  if (!confirm(`NGワード「${word}」を削除しますか？`)) return;
  if (!currentGuildId) return;

  try {
    const res = await fetch(`/api/ng/${encodeURIComponent(word)}?guild_id=${currentGuildId}`, {
      method: "DELETE"
    });
    if (res.ok) {
      showToast(`NGワード「${word}」を削除しました`, "success");
      loadNgWords(currentGuildId);
    } else {
      showToast("NGワードの削除に失敗しました", "error");
    }
  } catch (err) {
    console.error("Failed to delete NG word:", err);
    showToast("通信エラーが発生しました", "error");
  }
}

async function importDefaultNgWords() {
  if (!currentGuildId) return;
  if (!confirm("一般的な標準NGワードプリセット（差別用語・露骨な性的語句等）を一括登録しますか？\n（既に登録済みの単語は重複登録されません）")) {
    return;
  }

  try {
    const res = await fetch("/api/ng/import_preset", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ guild_id: currentGuildId })
    });
    if (res.ok) {
      const data = await res.json();
      showToast(`標準NGワード ${data.imported_count} 件を一括登録しました 📋`, "success");
      loadNgWords(currentGuildId);
    } else {
      showToast("プリセットの登録に失敗しました", "error");
    }
  } catch (err) {
    console.error("Failed to import default NG words:", err);
    showToast("通信エラーが発生しました", "error");
  }
}

// --- 単語辞書管理 ---

let allDictWords = [];
let currentFilteredWords = [];
let currentlyEditingWord = null;
let selectedDictWords = new Set();

async function loadDictionary(guildId) {
  if (!guildId) return;
  try {
    const res = await fetch(`/api/dict?guild_id=${guildId}`);
    const data = await res.json();
    allDictWords = data.dictionary || [];
    const validSet = new Set(allDictWords.map(item => item.word));
    selectedDictWords.forEach(w => {
      if (!validSet.has(w)) selectedDictWords.delete(w);
    });
    currentlyEditingWord = null;
    applyDictFilter();
    // AI提案単語も並行してロード
    loadAiSuggestions(guildId);
  } catch (e) {
    console.error("Failed to load dictionary:", e);
  }
}

let currentAiSuggestions = [];

async function loadAiSuggestions(guildId) {
  if (!guildId) return;
  try {
    const res = await fetch(`/api/dict/ai/suggestions?guild_id=${guildId}`);
    if (!res.ok) return;
    const data = await res.json();
    currentAiSuggestions = data.suggestions || [];
    renderAiSuggestions(currentAiSuggestions);
  } catch (e) {
    console.error("Failed to load AI suggestions:", e);
  }
}

function renderAiSuggestions(suggestions) {
  const container = document.getElementById("ai-sugg-list");
  const countBadge = document.getElementById("ai-sugg-count");
  if (!container) return;

  if (countBadge) {
    countBadge.textContent = `${suggestions.length}件`;
    countBadge.style.background = suggestions.length > 0 ? "#5865f2" : "#4e5058";
  }

  if (suggestions.length === 0) {
    container.innerHTML = `
      <div style="font-size:13px;color:var(--text-muted);padding:10px 0;text-align:center;">
        現在、未承認のAI学習候補はありません。ユーザーの未知語発言や ❌ リアクションから自動提案されます。
      </div>
    `;
    return;
  }

  container.innerHTML = "";
  suggestions.forEach(item => {
    const card = document.createElement("div");
    card.style.cssText = "display:flex;align-items:center;justify-content:space-between;background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.08);border-radius:8px;padding:10px 14px;gap:12px;flex-wrap:wrap;";

    const sourceBadge = item.source === "reaction"
      ? `<span class="badge" style="background:#e67e22;color:white;font-size:10px;">❌ リアクション指摘</span>`
      : `<span class="badge" style="background:#3498db;color:white;font-size:10px;">💡 未知語検知</span>`;

    const reasonHtml = item.reason
      ? `<div style="font-size:11px;color:var(--text-muted);margin-top:2px;">理由: ${escapeHtml(item.reason)}</div>`
      : "";

    card.innerHTML = `
      <div style="flex:1;min-width:200px;">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <span style="font-weight:700;font-size:14px;color:var(--text-normal);">${escapeHtml(item.word)}</span>
          <span style="color:var(--text-muted);">➔</span>
          <span style="font-weight:700;font-size:14px;color:#23a55a;">${escapeHtml(item.suggested_reading)}</span>
          ${sourceBadge}
        </div>
        ${reasonHtml}
      </div>
      <div style="display:flex;gap:8px;">
        <button type="button" class="btn btn-primary btn-sm" style="background:#23a55a;border-color:#23a55a;" onclick="approveAiSuggestion(${item.id})">
          ✅ 承認して登録
        </button>
        <button type="button" class="btn btn-secondary btn-sm" style="color:#ed4245;" onclick="rejectAiSuggestion(${item.id})">
          ✕ 破棄
        </button>
      </div>
    `;
    container.appendChild(card);
  });
}

async function approveAiSuggestion(id) {
  try {
    const res = await fetch(`/api/dict/ai/suggestions/${id}/approve`, { method: "POST" });
    const data = await res.json();
    if (res.ok && data.success) {
      showToast(`単語「${data.approved.word}」➔「${data.approved.suggested_reading}」を辞書に登録しました`, "success");
      const curGuild = currentGuildId;
      await loadDictionary(curGuild);
      await loadAiSuggestions(curGuild);
    } else {
      showToast(data.error || "承認に失敗しました", "error");
    }
  } catch (e) {
    console.error("Failed to approve AI suggestion:", e);
    showToast("承認中にエラーが発生しました", "error");
  }
}

async function rejectAiSuggestion(id) {
  try {
    const res = await fetch(`/api/dict/ai/suggestions/${id}/reject`, { method: "POST" });
    if (res.ok) {
      showToast("提案を破棄しました", "info");
      const curGuild = currentGuildId;
      await loadAiSuggestions(curGuild);
    } else {
      showToast("破棄に失敗しました", "error");
    }
  } catch (e) {
    console.error("Failed to reject AI suggestion:", e);
    showToast("破棄中にエラーが発生しました", "error");
  }
}

function applyDictFilter() {
  const searchInput = document.getElementById("dict-search-input");
  const query = searchInput ? searchInput.value.toLowerCase().trim() : "";
  if (query) {
    currentFilteredWords = allDictWords.filter(item => 
      item.word.toLowerCase().includes(query) || item.reading.toLowerCase().includes(query)
    );
  } else {
    currentFilteredWords = [...allDictWords];
  }
  renderDictionaryTable(currentFilteredWords);
}

function filterDictionary() {
  currentlyEditingWord = null;
  applyDictFilter();
}

let dictPreviewAudio = null;

async function playDictWordPreview(encodedReading, btn) {
  let reading = "";
  try {
    reading = decodeURIComponent(encodedReading);
  } catch (e) {
    reading = encodedReading;
  }
  if (!reading) return;

  if (dictPreviewAudio) {
    dictPreviewAudio.pause();
    dictPreviewAudio = null;
  }

  const origText = btn ? btn.textContent : "🔊 試聴";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "⌛ 生成中";
  }

  try {
    const speakerId = currentVoiceSettings ? currentVoiceSettings.speaker_id : "nanami";
    const res = await fetch("/api/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        text: reading,
        speaker_id: speakerId,
        pitch: "0%",
        speed: 1.0
      })
    });

    if (res.ok) {
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      dictPreviewAudio = new Audio(url);
      dictPreviewAudio.volume = 0.8;
      dictPreviewAudio.play();
      if (btn) btn.textContent = "🔊 再生中";
      dictPreviewAudio.onended = () => {
        if (btn) {
          btn.disabled = false;
          btn.textContent = origText;
        }
      };
      dictPreviewAudio.onerror = () => {
        if (btn) {
          btn.disabled = false;
          btn.textContent = origText;
        }
      };
    } else {
      showToast("試聴音声の生成に失敗しました", "error");
      if (btn) {
        btn.disabled = false;
        btn.textContent = origText;
      }
    }
  } catch (e) {
    console.error("Dict preview error:", e);
    showToast("試聴リクエスト中にエラーが発生しました", "error");
    if (btn) {
      btn.disabled = false;
      btn.textContent = origText;
    }
  }
}

function renderDictionaryTable(words) {
  const tbody = document.getElementById("dict-table-body");
  const countSpan = document.getElementById("dict-count");
  const selectAllEl = document.getElementById("dict-select-all");
  if (!tbody) return;

  if (countSpan) countSpan.textContent = `${words.length}件`;
  tbody.innerHTML = "";
  updateDictBatchDeleteBtn();

  if (words.length === 0) {
    if (selectAllEl) selectAllEl.checked = false;
    tbody.innerHTML = `<tr><td colspan="4" style="text-align:center;color:var(--text-muted);padding:24px;">登録されている単語はありません</td></tr>`;
    return;
  }

  let allSelected = true;
  words.forEach((item, idx) => {
    const isChecked = selectedDictWords.has(item.word);
    if (!isChecked) allSelected = false;
    const encodedWord = safeEncodeAttrUri(item.word);
    const encodedReading = safeEncodeAttrUri(item.reading);

    const tr = document.createElement("tr");
    tr.id = `dict-row-${idx}`;
    if (isChecked) tr.style.background = "rgba(237, 66, 69, 0.08)";

    if (currentlyEditingWord !== null && currentlyEditingWord === item.word) {
      // 編集モード
      tr.innerHTML = `
        <td style="text-align:center;padding:6px 12px;">
          <input type="checkbox" class="dict-word-checkbox" data-word="${encodedWord}" ${isChecked ? "checked" : ""} onchange="onDictWordSelectChange(this)" style="cursor:pointer;">
        </td>
        <td style="padding:6px 12px;">
          <input type="text" id="edit-word-input" class="form-input" style="padding:6px 10px;font-size:13px;width:100%;font-weight:600;" value="${escapeHtml(item.word)}" placeholder="単語" required>
        </td>
        <td style="padding:6px 12px;">
          <input type="text" id="edit-reading-input" class="form-input" style="padding:6px 10px;font-size:13px;width:100%;" value="${escapeHtml(item.reading)}" placeholder="読み方" required>
        </td>
        <td style="text-align:right;white-space:nowrap;padding:6px 12px;">
          <button type="button" class="btn btn-secondary btn-sm" onclick="playDictWordPreview(safeEncodeAttrUri(document.getElementById('edit-reading-input').value), this)" title="入力中の読み方を試聴" style="margin-right:6px;">🔊 試聴</button>
          <button type="button" class="btn btn-primary btn-sm" onclick="saveEditDictWord(${idx})" style="margin-right:6px;">保存</button>
          <button type="button" class="btn btn-secondary btn-sm" onclick="cancelEditDictWord()">取消</button>
        </td>
      `;
    } else {
      // 通常表示
      tr.innerHTML = `
        <td style="text-align:center;">
          <input type="checkbox" class="dict-word-checkbox" data-word="${encodedWord}" ${isChecked ? "checked" : ""} onchange="onDictWordSelectChange(this)" style="cursor:pointer;">
        </td>
        <td style="font-weight:600;">${escapeHtml(item.word)}</td>
        <td>${escapeHtml(item.reading)}</td>
        <td style="text-align:right;white-space:nowrap;">
          <button type="button" class="btn btn-secondary btn-sm" onclick="playDictWordPreview('${encodedReading}', this)" title="読み方を試聴" style="margin-right:6px;">🔊 試聴</button>
          <button type="button" class="btn btn-secondary btn-sm" onclick="startEditDictWord(${idx})" style="margin-right:6px;">編集</button>
          <button type="button" class="btn btn-danger btn-sm" onclick="deleteDictWord('${encodedWord}')">削除</button>
        </td>
      `;
    }
    tbody.appendChild(tr);
  });

  if (selectAllEl) {
    selectAllEl.checked = words.length > 0 && allSelected;
  }

  // 編集モードの場合、入力欄へのフォーカスとキーバインド設定
  if (currentlyEditingWord !== null) {
    const wordInp = document.getElementById("edit-word-input");
    const readInp = document.getElementById("edit-reading-input");
    const onKey = (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        const curIdx = currentFilteredWords.findIndex(w => w.word === currentlyEditingWord);
        if (curIdx !== -1) saveEditDictWord(curIdx);
      } else if (e.key === "Escape") {
        e.preventDefault();
        cancelEditDictWord();
      }
    };
    if (wordInp) {
      wordInp.addEventListener("keydown", onKey);
      wordInp.focus();
      wordInp.select();
    }
    if (readInp) {
      readInp.addEventListener("keydown", onKey);
    }
  }
}

function onDictWordSelectChange(cb) {
  const encodedWord = cb.getAttribute("data-word") || "";
  if (!encodedWord) return;
  const word = decodeURIComponent(encodedWord);
  if (cb.checked) {
    selectedDictWords.add(word);
    if (cb.closest("tr")) cb.closest("tr").style.background = "rgba(237, 66, 69, 0.08)";
  } else {
    selectedDictWords.delete(word);
    if (cb.closest("tr")) cb.closest("tr").style.background = "";
  }
  updateDictBatchDeleteBtn();

  const selectAllEl = document.getElementById("dict-select-all");
  if (selectAllEl) {
    const allChecked = currentFilteredWords.length > 0 && currentFilteredWords.every(item => selectedDictWords.has(item.word));
    selectAllEl.checked = allChecked;
  }
}

function toggleSelectAllDictWords(checked) {
  currentFilteredWords.forEach(item => {
    if (checked) {
      selectedDictWords.add(item.word);
    } else {
      selectedDictWords.delete(item.word);
    }
  });
  renderDictionaryTable(currentFilteredWords);
}

function updateDictBatchDeleteBtn() {
  const btn = document.getElementById("dict-batch-delete-btn");
  if (!btn) return;
  const count = selectedDictWords.size;
  if (count > 0) {
    btn.style.display = "inline-flex";
    btn.textContent = `🗑️ 選択した ${count}件を削除`;
  } else {
    btn.style.display = "none";
  }
}

async function deleteSelectedDictWords() {
  const count = selectedDictWords.size;
  if (count === 0 || !currentGuildId) return;
  const targetWords = Array.from(selectedDictWords);
  const previewList = targetWords.slice(0, 5).map(w => `・${w}`).join("\n") + (count > 5 ? `\n...他 ${count - 5}件` : "");
  if (!confirm(`選択した ${count} 件の単語を辞書から一括削除しますか？\n\n${previewList}`)) return;

  try {
    const res = await fetch("/api/dict/delete_batch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ guild_id: currentGuildId, words: targetWords })
    });

    if (res.ok) {
      const data = await res.json();
      selectedDictWords.clear();
      updateDictBatchDeleteBtn();
      showToast(`単語 ${data.deleted_count ?? count} 件を一括削除しました（キャッシュ${data.purged_cache_count ?? 0}件パージ）`, "success");
      await loadDictionary(currentGuildId);
      return;
    }

    // 万一バックエンド一括APIが未反映の場合の個別削除フォールバック
    if (res.status === 404 || res.status === 405) {
      let deleted = 0;
      for (const w of targetWords) {
        const r = await fetch(`/api/dict/${encodeURIComponent(w)}?guild_id=${currentGuildId}`, { method: "DELETE" });
        if (r.ok) deleted++;
      }
      selectedDictWords.clear();
      updateDictBatchDeleteBtn();
      showToast(`単語 ${deleted} 件を一括削除しました`, "success");
      await loadDictionary(currentGuildId);
      return;
    }

    const err = await res.json().catch(() => ({}));
    showToast(err.error || "単語の一括削除に失敗しました", "error");
  } catch (err) {
    console.error("Failed to batch delete dictionary words:", err);
    showToast("削除中にエラーが発生しました", "error");
  }
}

function startEditDictWord(idx) {
  const item = currentFilteredWords[idx];
  if (!item) return;
  currentlyEditingWord = item.word;
  renderDictionaryTable(currentFilteredWords);
}

function cancelEditDictWord() {
  currentlyEditingWord = null;
  renderDictionaryTable(currentFilteredWords);
}

async function saveEditDictWord(idx) {
  if (!currentGuildId) {
    showToast("サーバーが選択されていません", "error");
    return;
  }
  const item = currentFilteredWords[idx];
  if (!item) return;

  const wordInp = document.getElementById("edit-word-input");
  const readInp = document.getElementById("edit-reading-input");
  if (!wordInp || !readInp) return;

  const newWord = wordInp.value.trim();
  const newReading = readInp.value.trim();

  if (!newWord || !newReading) {
    showToast("単語と読みの両方を入力してください", "error");
    return;
  }

  // 変更がない場合は単に閉じる
  if (newWord === item.word && newReading === item.reading) {
    cancelEditDictWord();
    return;
  }

  try {
    const res = await fetch("/api/dict", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        guild_id: currentGuildId,
        old_word: item.word,
        new_word: newWord,
        reading: newReading
      })
    });
    const data = await res.json();
    if (res.ok) {
      showToast(`単語「${newWord}」を更新しました（キャッシュ${data.purged_cache_count}件パージ）`, "success");
      currentlyEditingWord = null;
      await loadDictionary(currentGuildId);
    } else {
      showToast(data.error || "更新に失敗しました", "error");
    }
  } catch (e) {
    showToast("通信エラーが発生しました", "error");
  }
}

async function addDictWord(e) {
  e.preventDefault();
  if (!currentGuildId) {
    showToast("サーバーが選択されていません", "error");
    return;
  }

  const wordInput = document.getElementById("dict-new-word");
  const readingInput = document.getElementById("dict-new-reading");

  const word = wordInput.value.trim();
  const reading = readingInput.value.trim();

  if (!word || !reading) {
    showToast("単語と読みの両方を入力してください", "error");
    return;
  }

  try {
    const res = await fetch("/api/dict", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        guild_id: currentGuildId,
        word: word,
        reading: reading
      })
    });
    const data = await res.json();

    if (res.ok) {
      showToast(`単語「${word}」を登録しました（キャッシュ${data.purged_cache_count}件パージ）`, "success");
      wordInput.value = "";
      readingInput.value = "";
      loadDictionary(currentGuildId);
    } else {
      showToast(data.error || "登録に失敗しました", "error");
    }
  } catch (err) {
    showToast("通信エラーが発生しました", "error");
  }
}

async function deleteDictWord(encodedWord) {
  const word = decodeURIComponent(encodedWord);
  if (!confirm(`単語「${word}」を辞書から削除しますか？`)) return;

  try {
    const res = await fetch(`/api/dict/${encodedWord}?guild_id=${currentGuildId}`, { method: "DELETE" });
    const data = await res.json();
    if (res.ok) {
      showToast(`単語「${word}」を削除しました`, "success");
      loadDictionary(currentGuildId);
    } else {
      showToast(data.error || "削除に失敗しました", "error");
    }
  } catch (err) {
    showToast("削除中にエラーが発生しました", "error");
  }
}

// --- 👤 マイ個人辞書管理 (/api/me/dict) ---

function initUserDictListeners() {
  const form = document.getElementById("user-dict-add-form");
  if (form && !form.dataset.bound) {
    form.dataset.bound = "1";
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      await addUserDictWord();
    });
  }
}

async function loadUserDict() {
  const tbody = document.getElementById("user-dict-table-body");
  const countBadge = document.getElementById("user-dict-count");
  const noticeEl = document.getElementById("user-dict-password-notice");
  const bodyWrap = document.getElementById("user-dict-body");
  if (!tbody) return;

  try {
    const res = await fetch("/api/me/dict");
    if (!res.ok) return;
    const data = await res.json();
    if (data.requires_discord_login) {
      if (noticeEl) noticeEl.style.display = "block";
      if (bodyWrap) bodyWrap.style.display = "none";
      if (countBadge) countBadge.textContent = "0件";
      return;
    }
    if (noticeEl) noticeEl.style.display = "none";
    if (bodyWrap) bodyWrap.style.display = "block";

    const list = Array.isArray(data.dictionary) ? data.dictionary : [];
    if (countBadge) countBadge.textContent = `${list.length}件`;

    tbody.replaceChildren();
    if (list.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 3;
      td.style.textAlign = "center";
      td.style.color = "var(--text-muted)";
      td.style.fontSize = "12px";
      td.style.padding = "14px";
      td.textContent = "まだ個人辞書に単語は登録されていません";
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    list.forEach((entry) => {
      const tr = document.createElement("tr");
      const tdWord = document.createElement("td");
      tdWord.style.fontWeight = "600";
      tdWord.textContent = entry.word || "";

      const tdRead = document.createElement("td");
      tdRead.textContent = entry.reading || "";

      const tdAct = document.createElement("td");
      tdAct.style.textAlign = "right";
      tdAct.style.whiteSpace = "nowrap";

      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "btn btn-secondary btn-sm";
      editBtn.style.marginRight = "6px";
      editBtn.textContent = "転記";
      editBtn.addEventListener("click", () => {
        const wInp = document.getElementById("user-dict-word");
        const rInp = document.getElementById("user-dict-reading");
        if (wInp) wInp.value = entry.word || "";
        if (rInp) {
          rInp.value = entry.reading || "";
          rInp.focus();
        }
      });

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-danger btn-sm";
      delBtn.textContent = "削除";
      delBtn.addEventListener("click", () => {
        deleteUserDictWord(entry.word || "");
      });

      tdAct.appendChild(editBtn);
      tdAct.appendChild(delBtn);
      tr.appendChild(tdWord);
      tr.appendChild(tdRead);
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    });
  } catch (err) {
    console.error("Failed to load user dict:", err);
  }
}

async function addUserDictWord() {
  const wInp = document.getElementById("user-dict-word");
  const rInp = document.getElementById("user-dict-reading");
  if (!wInp || !rInp) return;
  const word = wInp.value.trim();
  const reading = rInp.value.trim();
  if (!word || !reading) {
    showToast("単語と読み方の両方を入力してください", "error");
    return;
  }
  try {
    const res = await fetch("/api/me/dict", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ word, reading }),
    });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
      showToast(`マイ個人辞書に「${word}」を登録しました`, "success");
      wInp.value = "";
      rInp.value = "";
      await loadUserDict();
    } else {
      showToast(data.error || "個人辞書の登録に失敗しました", "error");
    }
  } catch (err) {
    showToast("通信エラーが発生しました", "error");
  }
}

async function deleteUserDictWord(word) {
  if (!word) return;
  try {
    const res = await fetch(`/api/me/dict/${encodeURIComponent(word)}`, { method: "DELETE" });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
      showToast(`マイ個人辞書から「${word}」を削除しました`, "success");
      await loadUserDict();
    } else {
      showToast(data.error || "個人辞書の削除に失敗しました", "error");
    }
  } catch (err) {
    showToast("削除中にエラーが発生しました", "error");
  }
}

window.loadUserDict = loadUserDict;

// --- 共通 O(1) 英語カタカナ辞書管理 ---

let englishDictSearchTimer = null;

function _englishTierLabel(tier) {
  const labels = {
    custom: "カスタム(最優先)",
    builtin: "組込定番",
    alkana: "alkana辞書",
    system: "Sudachi抽出",
    e2k_cache: "e2kキャッシュ",
    e2k: "e2k自動推論",
    slang_skip: "スラング保護",
    unknown: "未変換"
  };
  return labels[tier] || tier || "-";
}

async function loadEnglishDict(searchQuery = "") {
  const tbody = document.getElementById("english-custom-table-body");
  const statsEl = document.getElementById("english-dict-stats");
  const countEl = document.getElementById("english-custom-count");
  if (!tbody && !statsEl) return;

  try {
    const qs = searchQuery ? `?q=${encodeURIComponent(searchQuery)}&limit=100` : "";
    const res = await fetch(`/api/english_dict${qs}`);
    if (!res.ok) return;
    const data = await res.json();
    const s = data.stats || {};

    if (statsEl) {
      const e2kBadge = s.e2k_available
        ? `<span class="badge" style="background:#23a55a;color:#fff;">e2k有効 (cache:${Number(s.e2k_cache_count || 0)})</span>`
        : `<span class="badge" style="background:#6b7280;color:#fff;">e2k無効</span>`;
      statsEl.innerHTML =
        `<span class="badge">カスタム:${Number(s.custom_count || 0)}</span>` +
        `<span class="badge">組込:${Number(s.builtin_count || 0)}</span>` +
        `<span class="badge">alkana:${Number(s.alkana_count || 0)}</span>` +
        `<span class="badge">Sudachi:${Number(s.system_count || 0)}</span>` +
        e2kBadge;
    }

    const customEntries = data.custom_entries || [];
    if (countEl) countEl.textContent = `${customEntries.length}件`;
    if (tbody) {
      if (customEntries.length === 0) {
        tbody.innerHTML = `<tr><td colspan="3" style="text-align:center;color:var(--text-muted);font-size:12px;">共通カスタム辞書への追加登録はまだありません（上のフォームから追加できます）</td></tr>`;
      } else {
        tbody.innerHTML = customEntries.map(item => `
          <tr>
            <td style="font-weight:600;">${escapeHtml(item.word)}</td>
            <td>${escapeHtml(item.reading)}</td>
            <td style="text-align:right;white-space:nowrap;">
              <button type="button" class="btn btn-secondary btn-sm" data-word="${escapeHtml(item.word)}" data-reading="${escapeHtml(item.reading)}" onclick="prefillEnglishDictForm(this.dataset.word, this.dataset.reading)">編集</button>
              <button type="button" class="btn btn-danger btn-sm" data-word="${escapeHtml(item.word)}" onclick="deleteEnglishDictWord(this.dataset.word)">削除</button>
            </td>
          </tr>
        `).join("");
      }
    }

    const searchBox = document.getElementById("english-search-results-box");
    const searchBody = document.getElementById("english-search-table-body");
    if (searchBox && searchBody) {
      const results = data.search_results || [];
      if (searchQuery) {
        searchBox.style.display = "block";
        if (results.length === 0) {
          searchBody.innerHTML = `<tr><td colspan="4" style="text-align:center;color:var(--text-muted);font-size:12px;">該当する登録単語はありません（「${escapeHtml(searchQuery)}」も発話時は自動推論されます）</td></tr>`;
        } else {
          searchBody.innerHTML = results.map(item => `
            <tr>
              <td style="font-weight:600;">${escapeHtml(item.word)}</td>
              <td>${escapeHtml(item.reading)}</td>
              <td><span style="font-size:11px;color:var(--text-muted);">${escapeHtml(_englishTierLabel(item.source))}</span></td>
              <td style="text-align:right;">
                <button type="button" class="btn btn-secondary btn-sm" data-word="${escapeHtml(item.word)}" data-reading="${escapeHtml(item.reading)}" onclick="prefillEnglishDictForm(this.dataset.word, this.dataset.reading)">上書き</button>
              </td>
            </tr>
          `).join("");
        }
      } else {
        searchBox.style.display = "none";
        searchBody.innerHTML = "";
      }
    }
  } catch (err) {
    console.error("Failed to load english dict:", err);
  }
}

function debouncedSearchEnglishDict() {
  if (englishDictSearchTimer) clearTimeout(englishDictSearchTimer);
  englishDictSearchTimer = setTimeout(() => {
    const inp = document.getElementById("english-dict-search");
    const q = inp ? inp.value.trim() : "";
    loadEnglishDict(q.length >= 2 ? q : "");
  }, 220);
}

function prefillEnglishDictForm(word, reading) {
  const wEl = document.getElementById("english-dict-word");
  const rEl = document.getElementById("english-dict-reading");
  if (wEl) wEl.value = word || "";
  if (rEl) {
    rEl.value = reading || "";
    rEl.focus();
  }
}

function toggleEnglishBatchBox() {
  const box = document.getElementById("english-dict-batch-box");
  if (!box) return;
  box.style.display = box.style.display === "none" ? "block" : "none";
}

async function addEnglishDictWord(e) {
  e.preventDefault();
  const wEl = document.getElementById("english-dict-word");
  const rEl = document.getElementById("english-dict-reading");
  const word = wEl ? wEl.value.trim() : "";
  const reading = rEl ? rEl.value.trim() : "";
  if (!word || !reading) {
    showToast("英単語とカタカナ読みを入力してください", "error");
    return;
  }
  try {
    const res = await fetch("/api/english_dict", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ word, reading })
    });
    const data = await res.json();
    if (res.ok) {
      showToast(`共通英語辞書に「${data.word} → ${data.reading}」を登録しました`, "success");
      if (wEl) wEl.value = "";
      if (rEl) rEl.value = "";
      const qInp = document.getElementById("english-dict-search");
      await loadEnglishDict(qInp && qInp.value.trim().length >= 2 ? qInp.value.trim() : "");
    } else {
      showToast(data.error || "登録に失敗しました", "error");
    }
  } catch (err) {
    showToast("通信エラーが発生しました", "error");
  }
}

async function importEnglishDictBatch() {
  const ta = document.getElementById("english-dict-batch-text");
  const raw = ta ? ta.value : "";
  const lines = raw.split(/\r?\n/);
  const items = [];
  for (const line of lines) {
    const s = line.trim();
    if (!s || s.startsWith("#")) continue;
    const m = s.match(/^([^\s:：\t,]+)\s*[:：\t,]+\s*(.+)$/);
    if (m && m[1].trim() && m[2].trim()) {
      items.push({ word: m[1].trim(), reading: m[2].trim() });
    }
  }
  if (items.length === 0) {
    showToast("有効な「英単語:カタカナ」行が見つかりません", "error");
    return;
  }
  try {
    const res = await fetch("/api/english_dict/import_batch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ items })
    });
    const data = await res.json();
    if (res.ok) {
      showToast(`${data.imported_count}件の英単語を共通辞書へ一括登録しました`, "success");
      if (ta) ta.value = "";
      toggleEnglishBatchBox();
      await loadEnglishDict();
    } else {
      showToast(data.error || "一括登録に失敗しました", "error");
    }
  } catch (err) {
    showToast("通信エラーが発生しました", "error");
  }
}

async function deleteEnglishDictWord(word) {
  if (!word || !confirm(`共通辞書から「${word}」を削除しますか？`)) return;
  try {
    const res = await fetch(`/api/english_dict/${encodeURIComponent(word)}`, { method: "DELETE" });
    const data = await res.json();
    if (res.ok) {
      showToast(`「${word}」を削除しました`, "success");
      await loadEnglishDict();
    } else {
      showToast(data.error || "削除に失敗しました", "error");
    }
  } catch (err) {
    showToast("削除中にエラーが発生しました", "error");
  }
}

async function previewEnglishDict(e) {
  e.preventDefault();
  const inp = document.getElementById("english-preview-input");
  const resBox = document.getElementById("english-preview-result");
  const text = inp ? inp.value.trim() : "";
  if (!text || !resBox) return;

  try {
    const res = await fetch("/api/english_dict/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text })
    });
    const data = await res.json();
    if (!res.ok) {
      showToast(data.error || "プレビューに失敗しました", "error");
      return;
    }
    const chips = (data.tokens || []).map(t => `
      <span style="display:inline-flex;align-items:center;gap:6px;padding:3px 8px;border-radius:6px;background:rgba(255,255,255,0.06);border:1px solid rgba(255,255,255,0.1);margin:2px 4px 2px 0;font-size:12px;">
        <b>${escapeHtml(t.word)}</b> → <span style="color:var(--primary);font-weight:600;">${escapeHtml(t.kana)}</span>
        <span style="color:var(--text-muted);font-size:11px;">[${escapeHtml(_englishTierLabel(t.tier))}]</span>
        ${t.tier !== "slang_skip" ? `<button type="button" class="btn btn-secondary btn-sm" style="padding:1px 6px;font-size:10px;" data-word="${escapeHtml(t.word)}" data-reading="${escapeHtml(t.kana)}" onclick="prefillEnglishDictForm(this.dataset.word, this.dataset.reading)">修正</button>` : ""}
      </span>
    `).join("");

    resBox.style.display = "block";
    resBox.innerHTML = `
      <div style="margin-bottom:6px;">変換結果: <b style="color:#23a55a;">${escapeHtml(data.converted || "")}</b></div>
      <div style="display:flex;flex-wrap:wrap;">${chips || '<span style="color:var(--text-muted);font-size:12px;">英単語が検出されませんでした</span>'}</div>
    `;
  } catch (err) {
    showToast("通信エラーが発生しました", "error");
  }
}

// --- 全サーバー共通 日本語・ゲーム用語辞書 ---

let _commonSearchTimer = null;

function initCommonDictListeners() {
  const previewForm = document.getElementById("common-preview-form");
  if (previewForm && !previewForm.dataset.bound) {
    previewForm.dataset.bound = "1";
    previewForm.addEventListener("submit", previewCommonDict);
  }

  const addForm = document.getElementById("common-dict-add-form");
  if (addForm && !addForm.dataset.bound) {
    addForm.dataset.bound = "1";
    addForm.addEventListener("submit", addCommonDictWord);
  }

  const batchToggleBtn = document.getElementById("common-dict-batch-toggle-btn");
  if (batchToggleBtn && !batchToggleBtn.dataset.bound) {
    batchToggleBtn.dataset.bound = "1";
    batchToggleBtn.addEventListener("click", toggleCommonBatchBox);
  }

  const batchCloseBtn = document.getElementById("common-dict-batch-close-btn");
  if (batchCloseBtn && !batchCloseBtn.dataset.bound) {
    batchCloseBtn.dataset.bound = "1";
    batchCloseBtn.addEventListener("click", toggleCommonBatchBox);
  }

  const batchImportBtn = document.getElementById("common-dict-batch-import-btn");
  if (batchImportBtn && !batchImportBtn.dataset.bound) {
    batchImportBtn.dataset.bound = "1";
    batchImportBtn.addEventListener("click", importCommonDictBatch);
  }

  const searchInp = document.getElementById("common-dict-search");
  if (searchInp && !searchInp.dataset.bound) {
    searchInp.dataset.bound = "1";
    searchInp.addEventListener("input", debouncedSearchCommonDict);
  }
}

function toggleCommonBatchBox() {
  const box = document.getElementById("common-dict-batch-box");
  if (!box) return;
  box.style.display = box.style.display === "none" ? "block" : "none";
}

function _commonSourceLabel(src) {
  if (src === "custom") return "カスタム(共通)";
  if (src === "system") return "初期プリセット";
  return String(src || "");
}

function prefillCommonDictForm(word, reading) {
  const wInp = document.getElementById("common-dict-word");
  const rInp = document.getElementById("common-dict-reading");
  if (wInp) wInp.value = String(word || "");
  if (rInp) {
    rInp.value = String(reading || "");
    rInp.focus();
  }
}

function _createTextBadge(label, text) {
  const span = document.createElement("span");
  span.style.padding = "2px 8px";
  span.style.borderRadius = "6px";
  span.style.background = "rgba(255,255,255,0.06)";
  span.style.border = "1px solid rgba(255,255,255,0.1)";
  span.textContent = `${label}: ${text}`;
  return span;
}

function _createEmptyTableRow(colSpan, text) {
  const tr = document.createElement("tr");
  const td = document.createElement("td");
  td.colSpan = colSpan;
  td.style.textAlign = "center";
  td.style.color = "var(--text-muted)";
  td.textContent = text;
  tr.appendChild(td);
  return tr;
}

async function loadCommonDict(searchQuery = "") {
  const customBody = document.getElementById("common-custom-table-body");
  const statsBox = document.getElementById("common-dict-stats");
  const countBadge = document.getElementById("common-custom-count");
  const searchBox = document.getElementById("common-search-results-box");
  const searchBody = document.getElementById("common-search-table-body");
  if (!customBody) return;

  try {
    const url = searchQuery
      ? `/api/common_dict?q=${encodeURIComponent(searchQuery)}&limit=100`
      : "/api/common_dict";
    const res = await fetch(url);
    if (!res.ok) return;
    const data = await res.json();

    if (statsBox && data.stats) {
      const s = data.stats;
      statsBox.replaceChildren(
        _createTextBadge("初期プリセット", `${Number(s.system_count || 0).toLocaleString()}語`),
        _createTextBadge("カスタム", `${Number(s.custom_count || 0)}件`),
        _createTextBadge("合計有効", `${Number(s.merged_count || 0).toLocaleString()}語`)
      );
    }

    const entries = data.custom_entries || [];
    if (countBadge) countBadge.textContent = `${entries.length}件`;

    if (entries.length === 0) {
      customBody.replaceChildren(_createEmptyTableRow(3, "カスタム登録は0件です"));
    } else {
      const rows = entries.map((item) => {
        const tr = document.createElement("tr");

        const tdWord = document.createElement("td");
        tdWord.style.fontWeight = "600";
        tdWord.textContent = item.word;

        const tdReading = document.createElement("td");
        tdReading.textContent = item.reading;

        const tdAction = document.createElement("td");
        tdAction.style.textAlign = "right";
        tdAction.style.whiteSpace = "nowrap";

        const editBtn = document.createElement("button");
        editBtn.type = "button";
        editBtn.className = "btn btn-secondary btn-sm";
        editBtn.style.marginRight = "6px";
        editBtn.textContent = "編集";
        editBtn.addEventListener("click", () => prefillCommonDictForm(item.word, item.reading));

        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn btn-danger btn-sm";
        delBtn.textContent = "削除";
        delBtn.addEventListener("click", () => {
          if (delBtn.dataset.confirming !== "1") {
            delBtn.dataset.confirming = "1";
            delBtn.textContent = "確定?";
            setTimeout(() => {
              if (delBtn.isConnected && delBtn.dataset.confirming === "1") {
                delBtn.dataset.confirming = "";
                delBtn.textContent = "削除";
              }
            }, 3000);
            return;
          }
          deleteCommonDictWord(item.word);
        });

        tdAction.appendChild(editBtn);
        tdAction.appendChild(delBtn);
        tr.appendChild(tdWord);
        tr.appendChild(tdReading);
        tr.appendChild(tdAction);
        return tr;
      });
      customBody.replaceChildren(...rows);
    }

    if (searchBox && searchBody) {
      if (searchQuery) {
        searchBox.style.display = "block";
        const sres = data.search_results || [];
        if (sres.length === 0) {
          searchBody.replaceChildren(_createEmptyTableRow(4, "一致する項目はありません"));
        } else {
          const srows = sres.map((item) => {
            const tr = document.createElement("tr");

            const tdWord = document.createElement("td");
            tdWord.style.fontWeight = "600";
            tdWord.textContent = item.word;

            const tdReading = document.createElement("td");
            tdReading.textContent = item.reading;

            const tdSrc = document.createElement("td");
            const srcBadge = document.createElement("span");
            srcBadge.style.fontSize = "11px";
            srcBadge.style.color = "var(--text-muted)";
            srcBadge.textContent = _commonSourceLabel(item.source);
            tdSrc.appendChild(srcBadge);

            const tdAct = document.createElement("td");
            tdAct.style.textAlign = "right";
            const copyBtn = document.createElement("button");
            copyBtn.type = "button";
            copyBtn.className = "btn btn-secondary btn-sm";
            copyBtn.textContent = "転記";
            copyBtn.addEventListener("click", () => prefillCommonDictForm(item.word, item.reading));
            tdAct.appendChild(copyBtn);

            tr.appendChild(tdWord);
            tr.appendChild(tdReading);
            tr.appendChild(tdSrc);
            tr.appendChild(tdAct);
            return tr;
          });
          searchBody.replaceChildren(...srows);
        }
      } else {
        searchBox.style.display = "none";
      }
    }
  } catch (err) {
    console.error("Failed to load common dict:", err);
  }
}

function debouncedSearchCommonDict() {
  if (_commonSearchTimer) clearTimeout(_commonSearchTimer);
  _commonSearchTimer = setTimeout(() => {
    const inp = document.getElementById("common-dict-search");
    const q = inp ? inp.value.trim() : "";
    loadCommonDict(q.length >= 1 ? q : "");
  }, 250);
}

async function addCommonDictWord(e) {
  e.preventDefault();
  const wInp = document.getElementById("common-dict-word");
  const rInp = document.getElementById("common-dict-reading");
  const word = wInp ? wInp.value.trim() : "";
  const reading = rInp ? rInp.value.trim() : "";
  if (!word || !reading) return;

  try {
    const res = await fetch("/api/common_dict", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ word, reading })
    });
    const data = await res.json();
    if (res.ok) {
      showToast(`「${data.word} → ${data.reading}」を共通辞書に登録しました`, "success");
      if (wInp) wInp.value = "";
      if (rInp) rInp.value = "";
      const qInp = document.getElementById("common-dict-search");
      await loadCommonDict(qInp && qInp.value.trim().length >= 1 ? qInp.value.trim() : "");
    } else {
      showToast(data.error || "登録に失敗しました", "error");
    }
  } catch (err) {
    showToast("登録中に通信エラーが発生しました", "error");
  }
}

async function importCommonDictBatch() {
  const ta = document.getElementById("common-dict-batch-text");
  const raw = ta ? ta.value.trim() : "";
  if (!raw) return;

  const items = [];
  for (const line of raw.split(/\r?\n/)) {
    const s = line.trim();
    if (!s || s.startsWith("#")) continue;
    const m = s.match(/^([^\t,：:]+?)\s*[:：\t,]+\s*(.+)$/);
    if (m && m[1].trim() && m[2].trim()) {
      items.push({ word: m[1].trim(), reading: m[2].trim() });
    }
  }
  if (items.length === 0) {
    showToast("有効な「単語:読み方」行が見つかりません", "error");
    return;
  }
  try {
    const res = await fetch("/api/common_dict/import_batch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ items })
    });
    const data = await res.json();
    if (res.ok) {
      showToast(`${data.imported_count}件の用語を共通辞書へ一括登録しました`, "success");
      if (ta) ta.value = "";
      toggleCommonBatchBox();
      await loadCommonDict();
    } else {
      showToast(data.error || "一括登録に失敗しました", "error");
    }
  } catch (err) {
    showToast("通信エラーが発生しました", "error");
  }
}

async function deleteCommonDictWord(word) {
  if (!word) return;
  try {
    const res = await fetch(`/api/common_dict?word=${encodeURIComponent(word)}`, { method: "DELETE" });
    const data = await res.json();
    if (res.ok) {
      showToast(`「${word}」を削除しました`, "success");
      const qInp = document.getElementById("common-dict-search");
      await loadCommonDict(qInp && qInp.value.trim().length >= 1 ? qInp.value.trim() : "");
    } else {
      showToast(data.error || "削除に失敗しました", "error");
    }
  } catch (err) {
    showToast("削除中にエラーが発生しました", "error");
  }
}

async function previewCommonDict(e) {
  e.preventDefault();
  const inp = document.getElementById("common-preview-input");
  const resBox = document.getElementById("common-preview-result");
  const text = inp ? inp.value.trim() : "";
  if (!text || !resBox) return;

  try {
    const res = await fetch("/api/common_dict/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text })
    });
    const data = await res.json();
    if (!res.ok) {
      showToast(data.error || "プレビューに失敗しました", "error");
      return;
    }

    const row1 = document.createElement("div");
    row1.style.marginBottom = "4px";
    const lbl1 = document.createElement("span");
    lbl1.style.color = "var(--text-muted)";
    lbl1.textContent = "1. 共通辞書適用: ";
    const val1 = document.createElement("b");
    val1.textContent = data.after_common_dict || "";
    row1.appendChild(lbl1);
    row1.appendChild(val1);

    const row2 = document.createElement("div");
    row2.style.marginBottom = "4px";
    const lbl2 = document.createElement("span");
    lbl2.style.color = "var(--text-muted)";
    lbl2.textContent = "2. +英語辞書 (クラウド向け): ";
    const val2 = document.createElement("b");
    val2.style.color = "#38bdf8";
    val2.textContent = data.after_english_and_dict || "";
    row2.appendChild(lbl2);
    row2.appendChild(val2);

    const row3 = document.createElement("div");
    const lbl3 = document.createElement("span");
    lbl3.style.color = "var(--text-muted)";
    lbl3.textContent = "3. +ローカルTTSかな補完 (VOICEVOX等向け): ";
    const val3 = document.createElement("b");
    val3.style.color = "#23a55a";
    val3.textContent = data.local_tts_kanji_converted || "";
    row3.appendChild(lbl3);
    row3.appendChild(val3);

    resBox.style.display = "block";
    resBox.replaceChildren(row1, row2, row3);
  } catch (err) {
    showToast("通信エラーが発生しました", "error");
  }
}

function parseBatchDictText(rawText) {
  if (!rawText) return { validItems: [], skippedLines: [] };
  const lines = rawText.split(/\r?\n/);
  const itemsMap = new Map();
  const skippedLines = [];

  for (let i = 0; i < lines.length; i++) {
    const rawLine = lines[i].trim();
    if (!rawLine) continue;

    let sepIdx = -1;
    let sepLen = 1;

    const zenColIdx = rawLine.lastIndexOf('：');
    const hanColIdx = rawLine.lastIndexOf(':');
    const tabIdx = rawLine.lastIndexOf('\t');

    if (zenColIdx !== -1 && (hanColIdx === -1 || zenColIdx >= hanColIdx)) {
      sepIdx = zenColIdx;
    } else if (hanColIdx !== -1) {
      sepIdx = hanColIdx;
    } else if (tabIdx !== -1) {
      sepIdx = tabIdx;
    }

    if (sepIdx > 0 && sepIdx < rawLine.length - 1) {
      const word = rawLine.slice(0, sepIdx).trim();
      const reading = rawLine.slice(sepIdx + sepLen).trim();
      if (word && reading) {
        itemsMap.set(word, { word, reading, lineNum: i + 1 });
        continue;
      }
    }

    skippedLines.push({ line: rawLine, lineNum: i + 1 });
  }

  return { validItems: Array.from(itemsMap.values()), skippedLines };
}

let dictConflictSelections = new Map();

function openDictBatchImportModal() {
  const modal = document.getElementById("dict-batch-modal");
  if (modal) {
    modal.style.display = "flex";
    dictConflictSelections.clear();
    const textarea = document.getElementById("dict-batch-textarea");
    if (textarea) {
      textarea.focus();
      onDictBatchInputChanged();
    }
  }
}

function closeDictBatchImportModal(e) {
  if (e && e.target !== e.currentTarget && !e.target.classList.contains("btn")) return;
  const modal = document.getElementById("dict-batch-modal");
  if (modal) modal.style.display = "none";
}

function onDictConflictChange(word, overwrite) {
  dictConflictSelections.set(word, overwrite);
  onDictBatchInputChanged(false); // 入力再パースはせずUI再描画
}

function setAllDictConflicts(overwrite) {
  const textarea = document.getElementById("dict-batch-textarea");
  if (!textarea) return;
  const { validItems } = parseBatchDictText(textarea.value);
  const existingMap = new Map((allDictWords || []).map(d => [d.word, d.reading]));
  validItems.forEach(item => {
    const existing = existingMap.get(item.word);
    if (existing !== undefined && existing !== item.reading) {
      dictConflictSelections.set(item.word, overwrite);
    }
  });
  onDictBatchInputChanged(false);
}

function onDictBatchInputChanged(clearSelections = true) {
  const textarea = document.getElementById("dict-batch-textarea");
  const container = document.getElementById("dict-batch-preview-container");
  const badgeNew = document.getElementById("dict-batch-badge-new");
  const badgeConflict = document.getElementById("dict-batch-badge-conflict");
  const badgeIdentical = document.getElementById("dict-batch-badge-identical");
  const conflictActions = document.getElementById("dict-batch-conflict-actions");
  const skipInfoEl = document.getElementById("dict-batch-skip-info");
  const tbody = document.getElementById("dict-batch-preview-tbody");
  const submitBtn = document.getElementById("dict-batch-submit-btn");

  if (!textarea) return;
  const { validItems, skippedLines } = parseBatchDictText(textarea.value);

  if (clearSelections) {
    // 不要になった単語をクリーンアップ
    const currentWords = new Set(validItems.map(it => it.word));
    for (const k of dictConflictSelections.keys()) {
      if (!currentWords.has(k)) dictConflictSelections.delete(k);
    }
  }

  if (validItems.length === 0 && skippedLines.length === 0) {
    if (container) container.style.display = "none";
    if (submitBtn) {
      submitBtn.disabled = true;
      submitBtn.textContent = "インポートを実行 (0件)";
    }
    return;
  }

  if (container) container.style.display = "block";

  // 既存辞書との突合判定
  const existingMap = new Map((allDictWords || []).map(d => [d.word, d.reading]));
  let newCount = 0;
  let conflictCount = 0;
  let identicalCount = 0;
  let toImportCount = 0;

  const analyzedItems = validItems.map(item => {
    const existing = existingMap.get(item.word);
    let status = "new"; // "new" | "conflict" | "identical"
    if (existing === undefined) {
      status = "new";
      newCount++;
      toImportCount++;
    } else if (existing === item.reading) {
      status = "identical";
      identicalCount++;
    } else {
      status = "conflict";
      conflictCount++;
      // デフォルトは上書き(true)
      const overwrite = dictConflictSelections.has(item.word) ? dictConflictSelections.get(item.word) : true;
      if (overwrite) {
        toImportCount++;
      }
    }
    return { ...item, existingReading: existing, status };
  });

  if (badgeNew) {
    badgeNew.textContent = `新規: ${newCount}件`;
  }
  if (badgeConflict) {
    badgeConflict.textContent = `競合: ${conflictCount}件`;
    badgeConflict.style.display = conflictCount > 0 ? "inline-block" : "none";
  }
  if (badgeIdentical) {
    badgeIdentical.textContent = `完全重複(スキップ): ${identicalCount}件`;
  }
  if (conflictActions) {
    conflictActions.style.display = conflictCount > 0 ? "flex" : "none";
  }

  if (skipInfoEl) {
    if (skippedLines.length > 0) {
      skipInfoEl.textContent = `※書式スキップ: ${skippedLines.length}行`;
      skipInfoEl.style.display = "inline";
    } else {
      skipInfoEl.style.display = "none";
    }
  }

  if (tbody) {
    tbody.innerHTML = "";
    const displayItems = analyzedItems.slice(0, 100);
    displayItems.forEach(item => {
      const tr = document.createElement("tr");
      tr.style.borderBottom = "1px solid rgba(255,255,255,0.05)";

      let statusHtml = "";
      let existingHtml = "";

      if (item.status === "new") {
        statusHtml = `<span class="badge" style="background:#23a55a;color:white;font-size:10px;">新規追加</span>`;
        existingHtml = `<span style="color:var(--text-dim);font-size:11px;">未登録</span>`;
      } else if (item.status === "identical") {
        tr.style.opacity = "0.5";
        statusHtml = `<span class="badge" style="background:#5c6069;color:white;font-size:10px;">完全重複 (除外)</span>`;
        existingHtml = `<span style="color:var(--text-muted);font-size:11px;">登録済み (${escapeHtml(item.existingReading)})</span>`;
      } else {
        // 競合
        const overwrite = dictConflictSelections.has(item.word) ? dictConflictSelections.get(item.word) : true;
        statusHtml = `
          <select class="input-field" style="font-size:11px;padding:2px 4px;width:auto;background:${overwrite ? 'rgba(235, 100, 52, 0.2)' : 'rgba(255, 255, 255, 0.08)'};border-color:${overwrite ? '#eb6434' : 'var(--border-color)'};"
            data-word="${escapeHtml(item.word)}"
            onchange="onDictConflictChange(this.getAttribute('data-word'), this.value === 'overwrite')">
            <option value="overwrite" ${overwrite ? 'selected' : ''}>⚠️ 上書き</option>
            <option value="skip" ${!overwrite ? 'selected' : ''}>⏭️ スキップ</option>
          </select>
        `;
        existingHtml = `<span style="color:#eb6434;font-size:11px;font-weight:600;">既存: ${escapeHtml(item.existingReading)}</span>`;
      }

      tr.innerHTML = `
        <td style="padding:6px 8px;">${statusHtml}</td>
        <td style="padding:6px 8px;word-break:break-all;color:var(--text-main);font-weight:500;">${escapeHtml(item.word)}</td>
        <td style="padding:6px 8px;word-break:break-all;color:var(--primary);font-weight:600;">${escapeHtml(item.reading)}</td>
        <td style="padding:6px 8px;word-break:break-all;">${existingHtml}</td>
      `;
      tbody.appendChild(tr);
    });

    if (analyzedItems.length > 100) {
      const tr = document.createElement("tr");
      tr.innerHTML = `<td colspan="4" style="padding:8px;text-align:center;color:var(--text-muted);font-size:11px;">...他 ${analyzedItems.length - 100} 件省略</td>`;
      tbody.appendChild(tr);
    }
  }

  if (submitBtn) {
    submitBtn.disabled = toImportCount === 0;
    submitBtn.textContent = `インポートを実行 (${toImportCount}件)`;
  }
}

async function executeDictBatchImport() {
  if (!currentGuildId) {
    showToast("サーバーが選択されていません", "error");
    return;
  }

  const textarea = document.getElementById("dict-batch-textarea");
  if (!textarea) return;

  const { validItems } = parseBatchDictText(textarea.value);
  const existingMap = new Map((allDictWords || []).map(d => [d.word, d.reading]));

  // 完全重複は除外、競合はoverwriteがtrueのもののみ、新規は含める
  const itemsToSubmit = [];
  validItems.forEach(item => {
    const existing = existingMap.get(item.word);
    if (existing === undefined) {
      itemsToSubmit.push({ word: item.word, reading: item.reading });
    } else if (existing === item.reading) {
      // 完全重複はスキップ（スルー）
    } else {
      const overwrite = dictConflictSelections.has(item.word) ? dictConflictSelections.get(item.word) : true;
      if (overwrite) {
        itemsToSubmit.push({ word: item.word, reading: item.reading });
      }
    }
  });

  if (itemsToSubmit.length === 0) {
    showToast("インポート対象がありません（すべて登録済みまたはスキップされました）", "warning");
    return;
  }

  const submitBtn = document.getElementById("dict-batch-submit-btn");
  if (submitBtn) {
    submitBtn.disabled = true;
    submitBtn.textContent = "インポート中...";
  }

  try {
    const payload = {
      guild_id: currentGuildId,
      items: itemsToSubmit
    };

    const res = await fetch("/api/dict/import_batch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });

    const data = await res.json();
    if (res.ok) {
      showToast(`${data.imported_count}件の単語をインポートしました！`, "success");
      textarea.value = "";
      dictConflictSelections.clear();
      onDictBatchInputChanged();
      closeDictBatchImportModal();
      loadDictionary(currentGuildId);
    } else {
      showToast(data.error || "インポートに失敗しました", "error");
    }
  } catch (e) {
    console.error("Batch import error:", e);
    showToast("通信エラーが発生しました", "error");
  } finally {
    if (submitBtn) {
      submitBtn.disabled = false;
      onDictBatchInputChanged(false);
    }
  }
}

// --- ユーザー名インポートモーダル ---

function openUserImportModal() {
  const preview = document.getElementById("import-my-name-preview");
  if (preview) {
    preview.textContent = currentUserName || "ログイン中ユーザー";
  }
  const modal = document.getElementById("user-import-modal");
  if (modal) modal.style.display = "flex";
}

function closeUserImportModal(e) {
  if (e && e.target !== e.currentTarget && !e.target.classList.contains("btn")) return;
  const modal = document.getElementById("user-import-modal");
  if (modal) modal.style.display = "none";
}

async function executeUserImport(scope) {
  if (!currentGuildId) {
    showToast("サーバーが選択されていません", "error");
    return;
  }

  try {
    const res = await fetch("/api/dict/import_users", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        guild_id: currentGuildId,
        scope: scope
      })
    });

    const data = await res.json();
    if (res.ok) {
      const scopeLabel = scope === "me" ? "あなたの表示名" : "サーバー全員の表示名";
      showToast(`${scopeLabel} をインポートしました（新規追加: ${data.imported_count}件）`, "success");
      closeUserImportModal();
      loadDictionary(currentGuildId);
    } else {
      showToast(data.error || "インポートに失敗しました", "error");
    }
  } catch (e) {
    showToast("通信エラーが発生しました", "error");
  }
}

// --- ギルドロール一覧 ---

async function loadGuildRoles(guildId) {
  if (!guildId) return;
  try {
    const res = await fetch(`/api/guilds/${guildId}/roles`);
    if (!res.ok) return;
    const data = await res.json();
    guildRoles = data.roles || [];

    const roleSelect = document.getElementById("cfg-admin-role");
    if (!roleSelect) return;

    // 現在選択されている値を保持
    const curVal = roleSelect.value;
    roleSelect.innerHTML = '<option value="0">ロール指定なし (管理者のみ許可)</option>';

    guildRoles.forEach(r => {
      const opt = document.createElement("option");
      opt.value = r.id;
      opt.textContent = `@${r.name}`;
      opt.style.color = r.color;
      roleSelect.appendChild(opt);
    });

    if (curVal) roleSelect.value = curVal;
  } catch (e) {
    console.error("Failed to load guild roles:", e);
  }
}

// --- ギルドチャンネル一覧 (VC / Text) & 自動参加ペアリング (稼働Bot数連動) ---

let currentGuildChannels = { voice: [], text: [] };
let cachedAutoJoinPairs = [];
let currentMaxAutoJoinPairs = 5;

function updateAutoJoinPairsHeader(maxPairs) {
  const count = Math.max(1, Math.min(10, maxPairs || 5));
  const labelEl = document.getElementById("auto-join-max-label");
  if (labelEl) labelEl.textContent = `最大${count}組`;

  const badgeEl = document.getElementById("auto-join-max-badge");
  if (badgeEl) badgeEl.textContent = `最大${count}VC同時`;

  const descEl = document.getElementById("auto-join-bots-desc");
  if (descEl) {
    descEl.textContent = count > 1 ? `1〜${count}号機` : `1号機`;
  }
}

async function loadGuildChannels(guildId) {
  if (!guildId) return;
  try {
    const res = await fetch(`/api/guilds/${guildId}/channels`);
    if (!res.ok) return;
    const data = await res.json();
    currentGuildChannels.voice = data.voice_channels || [];
    currentGuildChannels.text = data.text_channels || [];

    // ペアリングUIの再描画 (稼働Bot数連動)
    renderAutoJoinPairs(cachedAutoJoinPairs, currentMaxAutoJoinPairs);
  } catch (e) {
    console.error("Failed to load guild channels:", e);
  }
}

const AUTO_PAIR_TRANSLATE_LANGUAGES = [
  { code: "en", label: "英語 (en)" },
  { code: "zh", label: "中国語・簡体 (zh)" },
  { code: "zh-tw", label: "台湾語・繁体 (zh-tw)" },
  { code: "ko", label: "韓国語 (ko)" },
  { code: "es", label: "スペイン語 (es)" },
  { code: "fr", label: "フランス語 (fr)" },
  { code: "de", label: "ドイツ語 (de)" },
  { code: "pt", label: "ポルトガル語 (pt)" }
];

function renderAutoJoinPairs(pairs, maxPairs) {
  const container = document.getElementById("auto-join-pairs-list");
  if (!container) return;

  const count = typeof maxPairs === "number" ? Math.max(1, Math.min(10, maxPairs)) : (currentMaxAutoJoinPairs || 5);
  currentMaxAutoJoinPairs = count;
  updateAutoJoinPairsHeader(count);

  container.innerHTML = "";
  const voiceChannels = currentGuildChannels.voice || [];
  const textChannels = currentGuildChannels.text || [];

  for (let i = 0; i < count; i++) {
    const pair = (pairs && pairs[i])
      ? pairs[i]
      : { vc_id: "0", text_id: "0", translate_enabled: false, translate_lang: "en" };
    const isTransEnabled = !!pair.translate_enabled;
    const transLangVal = pair.translate_lang || "en";

    const row = document.createElement("div");
    row.className = "auto-pair-row";
    row.dataset.index = i;
    row.style.cssText = "display:flex;align-items:center;gap:10px;background:rgba(0,0,0,0.25);padding:10px 14px;border-radius:8px;border:1px solid rgba(255,255,255,0.05);flex-wrap:wrap;";

    // ペア番号バッジ
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.style.cssText = "background:#4f545c;color:white;font-size:12px;font-weight:700;min-width:64px;text-align:center;padding:4px 8px;";
    badge.textContent = `ペア #${i + 1}`;
    row.appendChild(badge);

    // VC選択
    const vcWrapper = document.createElement("div");
    vcWrapper.style.cssText = "flex:1;min-width:170px;";
    const vcSelect = document.createElement("select");
    vcSelect.className = "form-input auto-pair-vc";
    vcSelect.dataset.index = i;
    vcSelect.style.cssText = "width:100%;font-size:13px;padding:6px 10px;";
    
    let vcHtml = '<option value="0">🔇 未設定 (無効)</option>';
    voiceChannels.forEach(ch => {
      const isSel = String(ch.id) === String(pair.vc_id);
      vcHtml += `<option value="${escapeHtml(ch.id)}" ${isSel ? 'selected' : ''}>🔊 ${escapeHtml(ch.name)}</option>`;
    });
    vcSelect.innerHTML = vcHtml;
    vcWrapper.appendChild(vcSelect);
    row.appendChild(vcWrapper);

    // 矢印
    const arrow = document.createElement("span");
    arrow.style.cssText = "color:var(--text-dim);font-size:15px;font-weight:700;";
    arrow.textContent = "➔";
    row.appendChild(arrow);

    // Text選択
    const textWrapper = document.createElement("div");
    textWrapper.style.cssText = "flex:1;min-width:170px;";
    const textSelect = document.createElement("select");
    textSelect.className = "form-input auto-pair-text";
    textSelect.dataset.index = i;
    textSelect.style.cssText = "width:100%;font-size:13px;padding:6px 10px;";

    let textHtml = '<option value="0">💬 未設定 (無効)</option>';
    textChannels.forEach(ch => {
      const isSel = String(ch.id) === String(pair.text_id);
      textHtml += `<option value="${escapeHtml(ch.id)}" ${isSel ? 'selected' : ''}># ${escapeHtml(ch.name)}</option>`;
    });
    textSelect.innerHTML = textHtml;
    textWrapper.appendChild(textSelect);
    row.appendChild(textWrapper);

    // 翻訳オプション (ON/OFF + 翻訳先言語)
    const transWrapper = document.createElement("div");
    transWrapper.style.cssText = "display:flex;align-items:center;gap:6px;background:rgba(168,85,247,0.10);border:1px solid rgba(168,85,247,0.28);padding:4px 8px;border-radius:6px;";

    const transLabel = document.createElement("label");
    transLabel.style.cssText = "display:flex;align-items:center;gap:5px;cursor:pointer;font-size:12px;font-weight:600;white-space:nowrap;margin:0;";
    transLabel.title = "ONにするとこのチャンネルの投稿に翻訳を追加し、多言語は日本語へ訳して読み上げます";

    const transCheck = document.createElement("input");
    transCheck.type = "checkbox";
    transCheck.className = "auto-pair-translate";
    transCheck.dataset.index = i;
    transCheck.checked = isTransEnabled;
    transCheck.style.cssText = "width:16px;height:16px;cursor:pointer;accent-color:#a855f7;";

    const transSpan = document.createElement("span");
    transSpan.textContent = "🌐 翻訳";
    transLabel.appendChild(transCheck);
    transLabel.appendChild(transSpan);

    const transLangSelect = document.createElement("select");
    transLangSelect.className = "form-input auto-pair-translate-lang";
    transLangSelect.dataset.index = i;
    transLangSelect.style.cssText = `font-size:12px;padding:3px 6px;min-width:130px;opacity:${isTransEnabled ? '1' : '0.55'};`;
    transLangSelect.innerHTML = AUTO_PAIR_TRANSLATE_LANGUAGES.map(l =>
      `<option value="${l.code}" ${l.code === transLangVal ? 'selected' : ''}>${escapeHtml(l.label)}</option>`
    ).join("");

    transCheck.onchange = () => {
      transLangSelect.style.opacity = transCheck.checked ? "1" : "0.55";
    };

    transWrapper.appendChild(transLabel);
    transWrapper.appendChild(transLangSelect);
    row.appendChild(transWrapper);

    // クリアボタン
    const clearBtn = document.createElement("button");
    clearBtn.type = "button";
    clearBtn.className = "btn btn-secondary";
    clearBtn.style.cssText = "padding:5px 10px;font-size:12px;background:rgba(255,255,255,0.08);color:var(--text-dim);border:none;border-radius:4px;cursor:pointer;";
    clearBtn.textContent = "解除";
    clearBtn.title = "このペアを未設定にする";
    clearBtn.onclick = () => clearAutoJoinPair(i);
    row.appendChild(clearBtn);

    container.appendChild(row);
  }
}

function clearAutoJoinPair(index) {
  const vcSelect = document.querySelector(`.auto-pair-vc[data-index="${index}"]`);
  const textSelect = document.querySelector(`.auto-pair-text[data-index="${index}"]`);
  const transCheck = document.querySelector(`.auto-pair-translate[data-index="${index}"]`);
  const transLangSelect = document.querySelector(`.auto-pair-translate-lang[data-index="${index}"]`);
  if (vcSelect) vcSelect.value = "0";
  if (textSelect) textSelect.value = "0";
  if (transCheck) transCheck.checked = false;
  if (transLangSelect) {
    transLangSelect.value = "en";
    transLangSelect.style.opacity = "0.55";
  }
  if (cachedAutoJoinPairs && cachedAutoJoinPairs[index]) {
    cachedAutoJoinPairs[index] = { vc_id: "0", text_id: "0", translate_enabled: false, translate_lang: "en" };
  }
}
window.clearAutoJoinPair = clearAutoJoinPair;
window.renderAutoJoinPairs = renderAutoJoinPairs;

// --- ボット設定 (ギルド別) ---

async function loadBotConfig(guildId) {
  if (!guildId) return;
  try {
    const res = await fetch(`/api/config?guild_id=${guildId}`);
    if (res.status === 403) {
      updatePermissionsUI();
      return;
    }
    const cfg = await res.json();

    document.getElementById("cfg-max-len").value = cfg.max_text_length || 50;
    document.getElementById("cfg-dedup-sec").value = cfg.dedup_window_seconds || 5.0;
    document.getElementById("cfg-dedup-len").value = cfg.dedup_max_length || 10;
    
    // 自動参加ペアリング (稼働Bot数連動)
    if (typeof cfg.max_auto_join_pairs === "number") {
      currentMaxAutoJoinPairs = cfg.max_auto_join_pairs;
    } else if (typeof cfg.active_bot_count === "number") {
      currentMaxAutoJoinPairs = cfg.active_bot_count;
    }
    cachedAutoJoinPairs = cfg.auto_join_pairs || [];
    renderAutoJoinPairs(cachedAutoJoinPairs, currentMaxAutoJoinPairs);

    // 読み上げ除外プレフィックス
    renderIgnorePrefixesUI(cfg.ignore_prefixes || [";", "；"]);
    renderSkipWordsUI(cfg.skip_words || []);

    // 発言者名（サーバーネーム）読み上げ
    const readUserCheckbox = document.getElementById("cfg-read-username");
    if (readUserCheckbox) {
      readUserCheckbox.checked = !!cfg.read_username;
    }

    // ローカルTTS 漢字かな補完
    const localKanjiCheckbox = document.getElementById("cfg-local-tts-kanji");
    if (localKanjiCheckbox) {
      localKanjiCheckbox.checked = cfg.local_tts_kanji_reading !== undefined ? !!cfg.local_tts_kanji_reading : true;
    }

    // VC入退室通知読み上げ
    const announceVCCheckbox = document.getElementById("cfg-announce-vc");
    if (announceVCCheckbox) {
      announceVCCheckbox.checked = !!cfg.announce_vc_events;
    }

    // VCに参加していない人の読み上げを行わない
    const requireVcCheckbox = document.getElementById("cfg-require-vc-membership");
    if (requireVcCheckbox) {
      requireVcCheckbox.checked = !!cfg.require_vc_membership;
    }

    // 発言者ごとに左右の位置を分ける
    const voicePanningCheckbox = document.getElementById("cfg-voice-panning");
    if (voicePanningCheckbox) {
      voicePanningCheckbox.checked = !!cfg.voice_panning_enabled;
    }

    // 投稿テキスト自動翻訳表示
    const ttsTransCheckbox = document.getElementById("cfg-tts-translate-enabled");
    if (ttsTransCheckbox) {
      ttsTransCheckbox.checked = !!cfg.tts_translate_enabled;
    }
    const ttsTransLangSelect = document.getElementById("cfg-tts-translate-lang");
    if (ttsTransLangSelect) {
      ttsTransLangSelect.value = cfg.tts_translate_lang || "en";
    }

    // 最大許容沈黙 (遅い・止まったと感じるまでの秒数)
    const specTimeoutInput = document.getElementById("cfg-speculative-timeout");
    if (specTimeoutInput) {
      const currentVal = (cfg.max_silence_seconds !== undefined && cfg.max_silence_seconds !== null) ? cfg.max_silence_seconds : 1.5;
      specTimeoutInput.value = currentVal;
      updateSpecPresetButtons(currentVal);
    }

    // 防災速報設定
    const disasterEnabled = document.getElementById("cfg-disaster-enabled");
    if (disasterEnabled) {
      disasterEnabled.checked = cfg.disaster_alert_enabled !== false;
    }
    const disasterMinScale = document.getElementById("cfg-disaster-min-scale");
    if (disasterMinScale) {
      disasterMinScale.value = String(cfg.disaster_min_scale || 30);
    }
    const disasterPref = document.getElementById("cfg-disaster-pref");
    if (disasterPref) {
      disasterPref.value = cfg.disaster_pref_filter || "";
    }
    const disasterWeather = document.getElementById("cfg-disaster-weather");
    if (disasterWeather) {
      disasterWeather.checked = cfg.disaster_alert_weather !== false;
    }
    const disasterVolume = document.getElementById("cfg-disaster-volume");
    if (disasterVolume) {
      const volPct = Math.round(parseFloat(cfg.disaster_volume !== undefined && cfg.disaster_volume !== null ? cfg.disaster_volume : 1.0) * 100);
      updateDisasterVolumeVal(volPct);
    }

    // 管理者ロール
    const roleSelect = document.getElementById("cfg-admin-role");
    if (roleSelect && cfg.admin_role_id) {
      roleSelect.value = String(cfg.admin_role_id);
    }

    // エラー連絡先 Discord ユーザーID (サーバー固有)
    const errorContactInput = document.getElementById("cfg-error-contact-user-id");
    if (errorContactInput) {
      errorContactInput.value = (cfg.error_contact_user_id && cfg.error_contact_user_id !== "0") ? String(cfg.error_contact_user_id) : "";
    }
    updateStandbyOneliner();
    updateClusterWorkerOneliner();
  } catch (e) {
    console.error("Failed to load bot config:", e);
  }
}

// --- 読み上げ除外プレフィックス UI制御 ---
let currentIgnorePrefixes = [";", "；"];

function renderIgnorePrefixesUI(prefixes) {
  currentIgnorePrefixes = Array.isArray(prefixes) ? [...prefixes] : [";", "；"];
  const container = document.getElementById("cfg-ignore-prefixes-tags");
  if (!container) return;

  if (currentIgnorePrefixes.length === 0) {
    container.innerHTML = '<span style="color:var(--text-muted);font-size:13px;font-style:italic;">(除外プレフィックスなし - 全てのメッセージが読み上げられます)</span>';
    return;
  }

  container.innerHTML = currentIgnorePrefixes.map((p, idx) => `
    <span class="badge" style="background:rgba(88,101,242,0.25); border:1px solid rgba(88,101,242,0.5); color:#fff; font-size:13px; padding:4px 8px; border-radius:4px; display:inline-flex; align-items:center; gap:6px;">
      <code>${escapeHtml(p)}</code>
      <button type="button" onclick="removeIgnorePrefixUI(${idx})" style="background:none; border:none; color:rgba(255,255,255,0.7); cursor:pointer; padding:0; line-height:1; font-size:14px;" title="削除">×</button>
    </span>
  `).join("");
}

function addIgnorePrefixFromInput() {
  const input = document.getElementById("cfg-ignore-prefix-input");
  if (!input) return;
  const val = input.value.trim();
  if (!val) return;

  const parts = val.split(/[,、\s]+/).filter(x => x.length > 0);
  for (const part of parts) {
    if (!currentIgnorePrefixes.includes(part)) {
      currentIgnorePrefixes.push(part.substring(0, 20));
    }
  }
  input.value = "";
  renderIgnorePrefixesUI(currentIgnorePrefixes);
}

function removeIgnorePrefixUI(idx) {
  if (idx >= 0 && idx < currentIgnorePrefixes.length) {
    currentIgnorePrefixes.splice(idx, 1);
    renderIgnorePrefixesUI(currentIgnorePrefixes);
  }
}

function resetIgnorePrefixesUI() {
  currentIgnorePrefixes = [";", "；"];
  renderIgnorePrefixesUI(currentIgnorePrefixes);
  showToast("除外プレフィックスをデフォルト（; と ；）にリセットしました（保存ボタンで確定）", "info");
}

// --- 読み上げキャンセル用ワード UI制御 ---
const DEFAULT_SKIP_WORDS = ["；："];
let currentSkipWords = [...DEFAULT_SKIP_WORDS];

function skipWordKey(word) {
  return word.trim().normalize("NFKC").toLowerCase();
}

function renderSkipWordsUI(words) {
  currentSkipWords = Array.isArray(words) ? [...words] : [];
  const container = document.getElementById("cfg-skip-words-tags");
  if (!container) return;
  if (currentSkipWords.length === 0) {
    container.innerHTML = '<span style="color:var(--text-muted);font-size:13px;font-style:italic;">(なし - /skip コマンドだけで止められます)</span>';
    return;
  }
  container.innerHTML = currentSkipWords.map((w, idx) => `
    <span class="badge" style="background:rgba(88,101,242,0.25); border:1px solid rgba(88,101,242,0.5); color:#fff; font-size:13px; padding:4px 8px; border-radius:4px; display:inline-flex; align-items:center; gap:6px;">
      <code>${escapeHtml(w)}</code>
      <button type="button" onclick="removeSkipWordUI(${idx})" style="background:none; border:none; color:rgba(255,255,255,0.7); cursor:pointer; padding:0; line-height:1; font-size:14px;" title="削除">×</button>
    </span>
  `).join("");
}

function addSkipWordFromInput() {
  const input = document.getElementById("cfg-skip-word-input");
  const word = input ? input.value.trim().substring(0, 20) : "";
  if (!word) return;
  if (currentSkipWords.some(w => skipWordKey(w) === skipWordKey(word))) {
    showToast("同じワードが登録されています（全角・半角は区別しません）", "info");
    return;
  }
  if (currentSkipWords.length >= 10) {
    showToast("キャンセル用ワードは10個までです", "error");
    return;
  }
  input.value = "";
  renderSkipWordsUI([...currentSkipWords, word]);
}

function removeSkipWordUI(idx) {
  renderSkipWordsUI(currentSkipWords.filter((_, i) => i !== idx));
}

function resetSkipWordsUI() {
  renderSkipWordsUI(DEFAULT_SKIP_WORDS);
  showToast("キャンセル用ワードをデフォルト（；：）に戻しました（保存ボタンで確定）", "info");
}

function selectSpecPreset(sec) {
  const input = document.getElementById("cfg-speculative-timeout");
  if (input) {
    input.value = sec.toFixed(1);
    updateSpecPresetButtons(sec);
  }
}

function onSpeculativeTimeoutInput(val) {
  const sec = parseFloat(val);
  updateSpecPresetButtons(sec);
}

function updateSpecPresetButtons(sec) {
  document.querySelectorAll(".preset-spec-btn").forEach(btn => {
    const btnSec = parseFloat(btn.getAttribute("data-sec"));
    if (!isNaN(sec) && Math.abs(sec - btnSec) < 0.05) {
      btn.style.background = "#5865f2";
      btn.style.color = "white";
      btn.style.borderColor = "#5865f2";
      btn.style.fontWeight = "700";
    } else {
      btn.style.background = "rgba(255,255,255,0.06)";
      btn.style.color = "var(--text-main)";
      btn.style.borderColor = "var(--border-color)";
      btn.style.fontWeight = "500";
    }
  });
}

async function saveBotConfig(e) {
  e.preventDefault();
  if (!currentGuildId) {
    showToast("サーバーが選択されていません", "error");
    return;
  }

  const maxLen = document.getElementById("cfg-max-len").value;
  const dedupSec = document.getElementById("cfg-dedup-sec").value;
  const dedupLen = document.getElementById("cfg-dedup-len").value;
  const adminRole = document.getElementById("cfg-admin-role")?.value || "0";
  const readUsername = document.getElementById("cfg-read-username")?.checked || false;
  const announceVCEvents = document.getElementById("cfg-announce-vc")?.checked || false;
  const ttsTranslateEnabled = document.getElementById("cfg-tts-translate-enabled")?.checked || false;
  const ttsTranslateLang = document.getElementById("cfg-tts-translate-lang")?.value || "en";
  const maxSilence = Math.max(1.0, Math.min(2.5, parseFloat(document.getElementById("cfg-speculative-timeout")?.value || 1.5)));

  const disasterEnabled = document.getElementById("cfg-disaster-enabled")?.checked ?? true;
  const disasterMinScale = parseInt(document.getElementById("cfg-disaster-min-scale")?.value || "30");
  const disasterPref = document.getElementById("cfg-disaster-pref")?.value?.trim() || "";
  const disasterWeather = document.getElementById("cfg-disaster-weather")?.checked ?? true;
  const disasterVolumeVal = parseInt(document.getElementById("cfg-disaster-volume")?.value || "100");
  const disasterVolume = Math.max(0.0, Math.min(2.0, disasterVolumeVal / 100.0));

  // 稼働Bot数連動のペアリングを抽出
  const pairs = [];
  const pairRows = document.querySelectorAll(".auto-pair-row");
  const countToExtract = pairRows.length > 0 ? pairRows.length : (currentMaxAutoJoinPairs || 5);
  for (let i = 0; i < countToExtract; i++) {
    const vcSelect = document.querySelector(`.auto-pair-vc[data-index="${i}"]`);
    const textSelect = document.querySelector(`.auto-pair-text[data-index="${i}"]`);
    const transCheck = document.querySelector(`.auto-pair-translate[data-index="${i}"]`);
    const transLangSelect = document.querySelector(`.auto-pair-translate-lang[data-index="${i}"]`);
    const vcId = vcSelect ? vcSelect.value : "0";
    const textId = textSelect ? textSelect.value : "0";
    if (vcId && vcId !== "0" && textId && textId !== "0") {
      pairs.push({
        vc_id: vcId,
        text_id: textId,
        translate_enabled: transCheck ? !!transCheck.checked : false,
        translate_lang: transLangSelect ? (transLangSelect.value || "en") : "en"
      });
    }
  }

  const payload = {
    guild_id: currentGuildId,
    max_text_length: parseInt(maxLen),
    dedup_window_seconds: parseFloat(dedupSec),
    dedup_max_length: parseInt(dedupLen),
    ignore_prefixes: currentIgnorePrefixes,
    skip_words: currentSkipWords,
    auto_join_pairs: pairs,
    auto_join_vc_id: pairs.length > 0 ? pairs[0].vc_id : "0",
    auto_join_text_channel_id: pairs.length > 0 ? pairs[0].text_id : "0",
    read_username: readUsername,
    local_tts_kanji_reading: document.getElementById("cfg-local-tts-kanji")?.checked ?? true,
    announce_vc_events: announceVCEvents,
    require_vc_membership: document.getElementById("cfg-require-vc-membership")?.checked ?? false,
    voice_panning_enabled: document.getElementById("cfg-voice-panning")?.checked ?? false,
    tts_translate_enabled: ttsTranslateEnabled,
    tts_translate_lang: ttsTranslateLang,
    max_silence_seconds: maxSilence,
    disaster_alert_enabled: disasterEnabled,
    disaster_min_scale: disasterMinScale,
    disaster_pref_filter: disasterPref,
    disaster_alert_weather: disasterWeather,
    disaster_volume: disasterVolume,
    error_contact_user_id: document.getElementById("cfg-error-contact-user-id")?.value?.trim() || ""
  };

  // 管理者の場合のみ管理者ロール変更を含める
  if (currentGuildPerms.is_admin) {
    payload.admin_role_id = adminRole;
  }

  try {
    const res = await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    const data = await res.json();
    if (res.ok) {
      showToast("サーバー別ボット設定を保存しました！", "success");
      cachedAutoJoinPairs = pairs;
    } else {
      showToast(data.error || "設定の保存に失敗しました", "error");
    }
  } catch (err) {
    showToast("通信エラーが発生しました", "error");
  }
}

function updateDisasterVolumeVal(val) {
  const v = Math.max(0, Math.min(200, parseInt(val) || 100));
  const el = document.getElementById("cfg-disaster-volume-val");
  if (el) el.textContent = `${v}%`;
  const slider = document.getElementById("cfg-disaster-volume");
  if (slider && slider.value !== String(v)) slider.value = String(v);
}

function setDisasterVolumePreset(val) {
  updateDisasterVolumeVal(val);
}

async function triggerDisasterTest(type) {
  if (!currentGuildId) {
    showToast("サーバーが選択されていません", "error");
    return;
  }
  const typeNames = {
    earthquake: "緊急地震速報",
    tsunami: "津波警報",
    weather: "気象特別警報"
  };
  const label = typeNames[type] || type;
  try {
    showToast(`防災速報テスト（${label}）を送信中...`, "info");
    const res = await fetch("/api/disaster/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ type: type, guild_id: currentGuildId })
    });
    const data = await res.json();
    if (res.ok) {
      showToast(data.message || `テスト（${label}）を発信しました！`, "success");
    } else {
      showToast(data.error || "テスト発信に失敗しました", "error");
    }
  } catch (err) {
    console.error("Failed to trigger disaster test:", err);
    showToast("通信エラーが発生しました", "error");
  }
}

// --- システム & キャッシュ統計 (TTS無料枠利用状況メーター含む) ---

async function loadStats(guildId) {
  const gId = guildId || currentGuildId;
  const url = gId ? `/api/stats?guild_id=${encodeURIComponent(gId)}` : "/api/stats";
  try {
    const res = await fetch(url, { cache: "no-store" });
    if (res.status === 403) {
      updatePermissionsUI();
      return;
    }
    const data = await res.json();

    // 1. キャッシュ使用量 (Cloud 10GB & VOICEVOX 20GB)
    const cache = data.cache || {};
    const cachePct = cache.max_bytes > 0 ? Math.min(100, (cache.used_bytes / cache.max_bytes) * 100) : 0;
    const fill = document.getElementById("cache-progress-fill");
    if (fill) fill.style.width = `${cachePct}%`;

    const usedEl = document.getElementById("cache-used-text");
    if (usedEl) usedEl.textContent = `${cache.used_mb || 0} MB (${cache.used_gb || 0} GB)`;
    const maxEl = document.getElementById("cache-max-text");
    if (maxEl) maxEl.textContent = `${cache.max_gb || 10.0} GB (上限)`;
    const filesEl = document.getElementById("cache-files-text");
    if (filesEl) filesEl.textContent = `${cache.file_count || 0} 個`;

    // VOICEVOX 20GB 専用キャッシュ
    const vvCache = data.cache_voicevox || {};
    const vvPct = vvCache.max_bytes > 0 ? Math.min(100, (vvCache.used_bytes / vvCache.max_bytes) * 100) : 0;
    const vvFill = document.getElementById("vv-cache-progress-fill");
    if (vvFill) vvFill.style.width = `${vvPct}%`;

    const vvUsedEl = document.getElementById("vv-cache-used-text");
    if (vvUsedEl) vvUsedEl.textContent = `${vvCache.used_mb || 0} MB (${vvCache.used_gb || 0} GB)`;
    const vvMaxEl = document.getElementById("vv-cache-max-text");
    if (vvMaxEl) vvMaxEl.textContent = `${vvCache.max_gb || 20.0} GB (上限)`;
    const vvFilesEl = document.getElementById("vv-cache-files-text");
    if (vvFilesEl) vvFilesEl.textContent = `${vvCache.file_count || 0} 個`;

    // 2. クラウドTTS利用状況 (Azure & Google & VOICEVOX)
    if (data.tts_usage) {
      renderTtsUsage(data.tts_usage);
    }

    // 2.5 稼働中Botプール一覧
    if (data.bot_pool) {
      renderBotPool(data.bot_pool);
    }

    if (data.latest_agent_version) {
      window.latestAgentVersion = data.latest_agent_version;
    }

    // 2.8 分散コンピュートノード一覧
    if (data.nodes) {
      renderWorkerNodes(data.nodes);
    }

    // 3. 接続ギルド一覧
    const guildsList = document.getElementById("guilds-list-container");
    if (guildsList && data.bot.guilds) {
      guildsList.innerHTML = "";
      data.bot.guilds.forEach(g => {
        const item = document.createElement("div");
        item.style.padding = "10px 14px";
        item.style.background = "rgba(0,0,0,0.2)";
        item.style.borderRadius = "8px";
        item.style.marginBottom = "8px";
        item.style.display = "flex";
        item.style.justifyContent = "space-between";
        item.style.alignItems = "center";

        const vcStatus = g.connected_vc 
          ? `<span class="badge" style="background:#23a55a;color:white;">🔊 ${escapeHtml(g.connected_vc)} に接続中</span>`
          : `<span style="font-size:12px;color:var(--text-dim);">VC未接続</span>`;

        item.innerHTML = `
          <div>
            <strong>${escapeHtml(g.name)}</strong>
            <span style="font-size:12px;color:var(--text-muted);margin-left:8px;">(メンバー: ${g.member_count}人)</span>
          </div>
          <div>${vcStatus}</div>
        `;
        guildsList.appendChild(item);
      });
    }
  } catch (e) {
    console.error("Failed to load stats:", e);
  }
}

function renderBotPool(botPool) {
  const container = document.getElementById("bot-pool-container");
  const countBadge = document.getElementById("bot-pool-count-badge");
  if (!container) return;

  if (countBadge) {
    const readyCount = botPool.filter(b => b.is_ready).length;
    countBadge.textContent = `${readyCount}/${botPool.length}台 稼働中`;
    countBadge.style.background = readyCount > 0 ? "#23a55a" : "#ed4245";

    // 稼働Bot数の変化を自動参加ペア設定の上限に同期 (最低1、最大10)
    if (readyCount > 0 && readyCount !== currentMaxAutoJoinPairs) {
      currentMaxAutoJoinPairs = Math.max(1, Math.min(10, readyCount));
      const autoJoinList = document.getElementById("auto-join-pairs-list");
      if (autoJoinList && autoJoinList.children.length > 0) {
        renderAutoJoinPairs(cachedAutoJoinPairs, currentMaxAutoJoinPairs);
      } else {
        updateAutoJoinPairsHeader(currentMaxAutoJoinPairs);
      }
    }
  }

  container.innerHTML = "";
  if (!botPool || botPool.length === 0) {
    container.innerHTML = '<div style="color:var(--text-dim);font-size:13px;">登録されているBotがありません</div>';
    return;
  }

  botPool.forEach(bot => {
    const card = document.createElement("div");
    card.style.padding = "10px 12px";
    card.style.background = "rgba(0,0,0,0.25)";
    card.style.border = bot.is_ready ? "1px solid rgba(88,101,242,0.3)" : "1px solid rgba(255,255,255,0.05)";
    card.style.borderRadius = "8px";
    card.style.fontSize = "13px";

    const isMain = bot.bot_index === 1;
    const roleBadge = isMain 
      ? '<span class="badge" style="background:#5865f2;color:white;font-size:11px;">1号機 (メイン/コマンド)</span>'
      : `<span class="badge" style="background:#4f545c;color:white;font-size:11px;">${bot.bot_index}号機 (ワーカー)</span>`;

    let vcInfo = '<span style="color:var(--text-dim);font-size:12px;">待機中 (VC未接続)</span>';
    if (bot.connected_vcs && bot.connected_vcs.length > 0) {
      const vcList = bot.connected_vcs.map(v => 
        `<div style="color:#23a55a;font-weight:600;font-size:12px;margin-top:2px;">🔊 ${escapeHtml(v.guild_name)}: ${escapeHtml(v.voice_channel_name)}${v.text_channel_name ? ` ( #${escapeHtml(v.text_channel_name)} )` : ''}</div>`
      ).join("");
      vcInfo = vcList;
    }

    card.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
        <span style="font-weight:700;color:var(--text-main);">${escapeHtml(bot.user)}</span>
        ${bot.is_ready ? '<span style="color:#23a55a;font-size:12px;">● オンライン</span>' : '<span style="color:#ed4245;font-size:12px;">○ オフライン</span>'}
      </div>
      <div style="margin-bottom:6px;">${roleBadge}</div>
      <div style="background:rgba(0,0,0,0.2);padding:6px 8px;border-radius:6px;">${vcInfo}</div>
    `;
    container.appendChild(card);
  });
}

function renderWorkerNodes(nodesData) {
  const container = document.getElementById("worker-nodes-container");
  if (!container) return;
  // 選択肢を開いている間や入力中に描き直すと操作が途切れるため、次の更新に回す
  const active = document.activeElement;
  if (active && container.contains(active) && ["SELECT", "INPUT"].includes(active.tagName)) return;

  const latestBadge = document.getElementById("worker-latest-version-badge");
  if (latestBadge) {
    let maxVer = window.latestAgentVersion || "";
    if (!maxVer) {
      for (const [engine, nodes] of Object.entries(nodesData || {})) {
        if (!Array.isArray(nodes)) continue;
        nodes.forEach(n => {
          if (n.agent_version && (!maxVer || n.agent_version > maxVer)) maxVer = n.agent_version;
        });
      }
    }
    if (maxVer) {
      latestBadge.textContent = `最新 Agent v${maxVer} (自律同期対応)`;
    }
  }

  container.innerHTML = "";

  // エンジン別ノードをマージして「物理マシン」単位に集約
  const allNodes = [];
  const seenHostIds = new Map(); // baseId → index in allNodes
  for (const [engine, nodes] of Object.entries(nodesData || {})) {
    if (!Array.isArray(nodes)) continue;
    nodes.forEach(n => {
      // IDは "{node_id}_{engine_name}" 形式 → baseIdを取り出す
      const baseId = n.id.replace(/_voicevox$|_sharevox$|_coeiroink$/, "");
      if (!seenHostIds.has(baseId)) {
        seenHostIds.set(baseId, allNodes.length);
        allNodes.push({ ...n, id: baseId, owner_name: n.owner_name || "", engines: [{ name: engine, ...n }] });
      } else {
        const idx = seenHostIds.get(baseId);
        if (!allNodes[idx].owner_name && n.owner_name) {
          allNodes[idx].owner_name = n.owner_name;
        }
        // 同一エンジンがすでに存在するかチェック (HTTP直接接続クラスタノードを優先し、WS仮想重複を統合)
        const existingEngineIdx = allNodes[idx].engines.findIndex(e => e.name === engine);
        if (existingEngineIdx >= 0) {
          if (n.url && !n.url.startsWith("ws://")) {
            allNodes[idx].engines[existingEngineIdx] = { name: engine, ...n };
          }
        } else {
          allNodes[idx].engines.push({ name: engine, ...n });
        }
        // specs/resourcesは有効なリソース情報を持つ方を優先マージ
        if (n.specs && Object.keys(n.specs).length > 0) {
          const prevSpecs = allNodes[idx].specs || {};
          const prevRes = prevSpecs.resources || {};
          const newRes = n.specs.resources || {};
          allNodes[idx].specs = {
            ...prevSpecs,
            ...n.specs,
            resources: (newRes.cpu_percent != null || newRes.mem_percent != null) ? newRes : prevRes
          };
        }
      }
    });
  }

  // カードの状態は 1 つ目のエンジンから引き継ぐため、使わない設定なら、使っているエンジンのものに替える
  allNodes.forEach(node => {
    if ((node.engine_state || "enabled") === "enabled") return;
    const used = node.engines.find(e => (e.engine_state || "enabled") === "enabled");
    node.is_healthy = used ? used.is_healthy : Boolean(node.agent_online);
  });

  if (allNodes.length === 0) {
    container.innerHTML = '<div style="color:var(--text-dim);font-size:13px;grid-column:1/-1;padding:20px;text-align:center;">登録されているWorkerノードがありません<br><small style="opacity:.6">セットアップスクリプトを実行するとここに表示されます</small></div>';
    return;
  }

  allNodes.forEach(node => {
    try {
      const specs = node.specs || {};
      const resources = specs.resources || {};
      const isMaster = node.id === "local_master" || node.id.includes("local_master");
      const rawHostname = specs.hostname || node.hostname || node.id;
      const hasGpu = specs.gpu || false;
      const gpuName = specs.gpu_name || "";
      const agentVersion = specs.agent_version || "";
      let nodeIp = "";
      if (node.url) {
        try {
          nodeIp = new URL(node.url).hostname;
        } catch (e) {
          nodeIp = (node.url.match(/https?:\/\/([^:/]+)/) || [])[1] || "";
        }
      }

    // ホスト名・マシン名の詳細解決
    const hostCandidate = specs.host_hostname || specs.hostname || node.hostname || rawHostname || "";
    const cleanCandidate = String(hostCandidate).replace(/^worker_/, '').trim();
    const isHexHost = /^[0-9a-fA-F]{12}$/i.test(cleanCandidate);

    let workerHostDisplay = cleanCandidate;
    if (isHexHost) {
      if (isMaster) {
        workerHostDisplay = specs.hostname || "MasterNode";
      } else if (specs.gpu_name) {
        const cleanGpu = String(specs.gpu_name).replace(/NVIDIA (GeForce )?/i, '').trim();
        workerHostDisplay = `Worker (${cleanGpu})`;
      } else if (specs.os_name || specs.os) {
        workerHostDisplay = `Worker (${specs.os_name || specs.os})`;
      } else {
        workerHostDisplay = `Worker (${cleanCandidate.substring(0, 6)})`;
      }
    } else if (!cleanCandidate || cleanCandidate === "local_master") {
      workerHostDisplay = isMaster ? (specs.hostname || "MasterNode") : (nodeIp ? `Worker (${nodeIp})` : "Worker Node");
    }

    // ボランティア判定は接続時にトークン種別で確定した is_volunteer のみで行う
    // (URL が ws:// やノード名の接頭辞で判定すると、WS トンネル接続のクラスタ Worker を誤認するため)
    const engineList = node.engines || [];
    const isVolunteer = engineList.length > 0 && engineList.every(e => e.is_volunteer === true);

    // 所有者名の解決: worker_settings > node.owner_name > engineList > specs
    const settingsOwner = (window._nodeSettings && window._nodeSettings[node.id]) ? (window._nodeSettings[node.id].owner_name || "") : "";
    let ownerName = settingsOwner || node.owner_name || (engineList.find(e => e.owner_name)?.owner_name || "") || (specs.owner_name || specs.owner || "");
    const ownerUserId = (window._nodeSettings && window._nodeSettings[node.id]) ? (window._nodeSettings[node.id].owner_user_id || 0) : (node.owner_user_id || 0);

    // 1. Agent のオンライン/オフライン判定 (ハートビート疎通)
    const hbAgo = node.last_heartbeat_ago;
    const isAgentOnline = isMaster || (node.agent_online !== undefined ? Boolean(node.agent_online) : (hbAgo != null && hbAgo < 60));

    // OS種類の解決
    let workerOsDisplay = specs.os_name || specs.os || specs.platform || "";
    if (!workerOsDisplay) {
      workerOsDisplay = isMaster ? "Ubuntu 26.04.1 LTS" : (isAgentOnline ? "検出中..." : "-");
    }

    // Docker version の解決
    let workerDockerDisplay = "N/A";
    if (specs.docker_version && specs.docker_version !== "N/A") {
      workerDockerDisplay = specs.docker_version.startsWith("v") ? specs.docker_version : `v${specs.docker_version}`;
    } else if (isVolunteer) {
      workerDockerDisplay = "N/A (ボランティア)";
    } else if (workerOsDisplay.includes("Windows") && !specs.docker_version) {
      workerDockerDisplay = "N/A (Windows/WSL)";
    } else if (isMaster) {
      workerDockerDisplay = "v29.4.2";
    }

    // 所有者バッジ
    let ownerBadge = '';
    if (ownerName) {
      ownerBadge = `<span class="worker-owner-badge" title="所有者 Discord ID: ${escapeHtml(ownerUserId || '-')}" style="background:rgba(80,230,255,0.12);border:1px solid rgba(80,230,255,0.35);color:#50e6ff;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:600;">👤 ${escapeHtml(ownerName)}</span>`;
    } else if (isMaster) {
      ownerBadge = `<span title="Botホスト環境" style="background:rgba(250,166,26,0.15);border:1px solid rgba(250,166,26,0.35);color:#ffcc66;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:600;">👑 ホスト</span>`;
    }

    // アイコン & 種別バッジ (エスケープ分離)
    const icon = isMaster ? "🏢" : (isVolunteer ? "🤝" : (hasGpu ? "🎮" : "🖥️"));
    const nodeName = isMaster ? (workerHostDisplay.includes("Master") ? workerHostDisplay : `${workerHostDisplay} (Master)`) : workerHostDisplay;
    const typeBadge = isVolunteer
      ? '<span style="background:rgba(88,101,242,0.25);border:1px solid rgba(88,101,242,0.5);color:#50e6ff;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:700;">🤝 ボランティア</span>'
      : (!isMaster ? '<span style="background:rgba(255,255,255,0.06);border:1px solid rgba(255,255,255,0.18);color:var(--text-normal);padding:1px 6px;border-radius:4px;font-size:10px;font-weight:700;">🏢 クラスタ</span>' : '');

    const agentBadge = isVolunteer
      ? '<span class="badge" style="background:rgba(88,101,242,0.2);color:#50e6ff;border:1px solid rgba(88,101,242,0.4);font-size:10px;font-weight:700;">⚡ WSS 常時接続</span>'
      : (isAgentOnline
        ? '<span class="badge" style="background:rgba(35,165,90,0.18);color:#23a55a;border:1px solid rgba(35,165,90,0.35);font-size:10px;font-weight:700;">🟢 Agent 稼働</span>'
        : (hbAgo != null && hbAgo <= 150
          ? `<span class="badge" style="background:rgba(250,166,26,0.18);color:#ffcc66;border:1px solid rgba(250,166,26,0.45);font-size:10px;font-weight:700;">🟡 接続待機中 (ハートビート待機)</span>`
          : `<span class="badge" style="background:rgba(240,71,71,0.18);color:#f04747;border:1px solid rgba(240,71,71,0.35);font-size:10px;font-weight:700;">🔴 Agent 不通 (${hbAgo != null ? Math.round(hbAgo)+'s前' : '待機中'})</span>`));

    // 2. エンジン全体の稼働状況判定
    const engines = node.engines || [];
    let runningEnginesCount = 0;
    let stoppedEnginesCount = 0;
    let unhealthyEnginesCount = 0;

    const usedEngines = engines.filter(e => (e.engine_state || "enabled") === "enabled");
    usedEngines.forEach(e => {
      const isRun = e.engine_running !== false && e.specs?.engine_running !== false;
      const isAvail = e.is_available ?? e.is_healthy;
      if (isRun && isAvail) {
        runningEnginesCount++;
      } else if (!isRun) {
        stoppedEnginesCount++;
      } else {
        unhealthyEnginesCount++;
      }
    });

    let engineSummaryBadge;
    if (node.draining) {
      engineSummaryBadge = '<span class="badge" style="background:#faa61a;color:#1e1f22;font-size:10px;font-weight:700;">⚠️ ドレイン中</span>';
    } else if (engines.length > 0 && usedEngines.length === 0) {
      engineSummaryBadge = '<span class="badge" style="background:#747f8d;color:white;font-size:10px;">使うエンジンなし</span>';
    } else if (!usedEngines.some(e => e.enabled !== false)) {
      engineSummaryBadge = '<span class="badge" style="background:#747f8d;color:white;font-size:10px;">無効</span>';
    } else if (!isAgentOnline) {
      if (hbAgo != null && hbAgo <= 150) {
        engineSummaryBadge = '<span class="badge" style="background:rgba(250,166,26,0.2);color:#faa61a;border:1px solid rgba(250,166,26,0.5);font-size:10px;font-weight:700;">🟡 再接続待機中</span>';
      } else {
        engineSummaryBadge = '<span class="badge" style="background:#f04747;color:white;font-size:10px;font-weight:700;">⚠️ ホスト不通</span>';
      }
    } else if (runningEnginesCount === usedEngines.length && usedEngines.length > 0) {
      engineSummaryBadge = '<span class="badge" style="background:#23a55a;color:white;font-size:10px;font-weight:700;">● 全エンジン稼働</span>';
    } else if (runningEnginesCount > 0) {
      engineSummaryBadge = `<span class="badge" style="background:#faa61a;color:#1e1f22;font-size:10px;font-weight:700;">⚠️ 一部稼働 (${runningEnginesCount}/${usedEngines.length})</span>`;
    } else {
      engineSummaryBadge = '<span class="badge" style="background:rgba(250,166,26,0.2);color:#faa61a;border:1px solid rgba(250,166,26,0.5);font-size:10px;font-weight:700;">⏸️ 全エンジン停止中</span>';
    }

    // リソースバー生成ヘルパー
    function makeBar(label, percent, color, sublabel) {
      if (percent == null) return '';
      const pct = Math.min(100, Math.max(0, percent));
      const barColor = pct > 85 ? '#f04747' : pct > 65 ? '#faa61a' : color;
      return `
        <div style="margin-bottom:6px;">
          <div style="display:flex;justify-content:space-between;font-size:10px;color:var(--text-dim);margin-bottom:2px;">
            <span>${label}</span>
            <span style="color:${barColor};font-weight:600;">${pct.toFixed(1)}%${sublabel ? ' <span style="color:var(--text-dim);font-weight:400;">('+sublabel+')</span>' : ''}</span>
          </div>
          <div style="height:5px;background:rgba(255,255,255,0.08);border-radius:3px;overflow:hidden;">
            <div style="height:100%;width:${pct}%;background:${barColor};border-radius:3px;transition:width 0.5s ease;"></div>
          </div>
        </div>`;
    }

    // CPU/メモリ/GPU バー
    const cpuBar  = makeBar("CPU", resources.cpu_percent, "#5865f2", null);
    const memUsed = resources.mem_used_gb != null ? `${resources.mem_used_gb}/${resources.mem_total_gb}GB` : null;
    const memBar  = makeBar("RAM", resources.mem_percent, "#00b0f4", memUsed);
    const gpuBar  = hasGpu && resources.gpu_util_percent != null
      ? makeBar(`GPU (${gpuName || 'GPU'})`, resources.gpu_util_percent, "#a8ff78",
          resources.gpu_mem_used_mb != null
            ? `VRAM ${Math.round(resources.gpu_mem_used_mb/1024*10)/10}/${Math.round(resources.gpu_mem_total_mb/1024*10)/10}GB`
            : null)
      : '';
    const gpuTemp = hasGpu && resources.gpu_temp_celsius != null
      ? `<span style="font-size:10px;color:${resources.gpu_temp_celsius > 80 ? '#f04747' : 'var(--text-dim)'};">🌡️ ${resources.gpu_temp_celsius}°C</span>`
      : '';
    const hasResourceData = resources.cpu_percent != null || resources.mem_percent != null;
    const cleanId = String(cleanCandidate || node.id || "worker").toLowerCase().replace(/[^a-zA-Z0-9_-]/g, "_");
    const sparklineSection = `
      <div style="margin-top:8px;background:rgba(0,0,0,0.24);border-radius:6px;padding:8px 10px;border:1px solid rgba(255,255,255,0.05);">
        <div style="display:flex;justify-content:space-between;align-items:center;font-size:10px;margin-bottom:4px;color:var(--text-dim);">
          <span style="display:flex;align-items:center;gap:4px;font-weight:600;color:var(--text-muted);">
            <span>📈</span> 直近負荷推移
          </span>
          <div style="display:flex;gap:8px;font-size:9px;">
            <span style="color:#5865f2;font-weight:600;">● CPU</span>
            <span style="color:#00b0f4;font-weight:600;">● RAM</span>
            ${hasGpu ? '<span style="color:#a8ff78;font-weight:600;">● GPU</span>' : ''}
          </div>
        </div>
        <div style="position:relative;width:100%;height:52px;">
          <canvas id="worker-sparkline-${cleanId}" data-node-key="${cleanId}" data-has-gpu="${hasGpu ? 'true' : 'false'}" style="width:100%;height:100%;display:block;"></canvas>
        </div>
      </div>
    `;

    const resourceSection = hasResourceData
      ? `<div style="margin-top:8px;padding-top:8px;border-top:1px solid rgba(255,255,255,0.06);">
           ${cpuBar}${memBar}${gpuBar}
           ${gpuTemp}
           ${sparklineSection}
         </div>`
      : (node.is_healthy && !isMaster
          ? `<div style="margin-top:8px;padding-top:8px;border-top:1px solid rgba(255,255,255,0.06);">
               <div style="font-size:10px;color:var(--text-dim);margin-bottom:6px;">リソース情報待機中... (次のハートビートで更新)</div>
               ${sparklineSection}
             </div>`
          : '');

    // エンジン別稼働状況 & セマフォスロット (視覚的ステータスを大幅強化)
    const engineBadges = engines.map(e => {
      const isRun = e.engine_running !== false && e.specs?.engine_running !== false;
      const isAvail = e.is_available ?? e.is_healthy;
      const activeCount = e.active_count || 0;
      const maxC = e.max_concurrent || 2;

      let badgeBg, badgeBorder, badgeColor, dot, statusText;
      const engineState = e.engine_state || "enabled";
      if (engineState !== "enabled") {
        const label = engineState === "removed" ? "削除" : "一時停止";
        return `<span style="background:rgba(255,255,255,0.05);border:1px solid rgba(255,255,255,0.15);color:var(--text-dim);padding:2px 7px;border-radius:5px;font-size:10px;display:inline-flex;align-items:center;gap:3px;margin-right:5px;margin-bottom:4px;">` +
          `<strong style="font-weight:700;">– ${escapeHtml(e.name)}</strong><span style="font-size:9px;">[${label}]</span></span>`;
      }
      if (isRun && isAvail) {
        badgeBg = 'rgba(35,165,90,0.16)';
        badgeBorder = 'rgba(35,165,90,0.4)';
        badgeColor = '#a8ff78';
        dot = '●';
        statusText = '稼働中';
      } else if (!isRun) {
        badgeBg = 'rgba(250,166,26,0.15)';
        badgeBorder = 'rgba(250,166,26,0.45)';
        badgeColor = '#faa61a';
        dot = '○';
        statusText = '停止中';
      } else {
        badgeBg = 'rgba(240,71,71,0.15)';
        badgeBorder = 'rgba(240,71,71,0.45)';
        badgeColor = '#ff7878';
        dot = '⚠️';
        statusText = '異常/隔離';
      }

      const activeBadge = activeCount > 0
        ? ` <span style="background:rgba(80,230,255,0.25);color:#50e6ff;padding:0 4px;border-radius:3px;font-weight:700;">${activeCount}/${maxC}</span>`
        : ` <span style="color:var(--text-dim);font-size:9px;">(${maxC}並列)</span>`;
      // ルーティング上の Tier (エンジン別の Tier 順における順位)
      const tierRank = Number(e.tier_rank) || 0;
      const tierBadgeHtml = tierRank > 0
        ? ` <span title="ルーティング Tier (${escapeHtml(String(e.tier_key || ''))})" style="background:rgba(255,255,255,0.08);color:var(--text-normal);padding:0 4px;border-radius:3px;font-size:9px;font-weight:700;">Tier${tierRank}</span>`
        : '';

      return `<span style="background:${badgeBg};border:1px solid ${badgeBorder};color:${badgeColor};padding:2px 7px;border-radius:5px;font-size:10px;display:inline-flex;align-items:center;gap:3px;margin-right:5px;margin-bottom:4px;" title="${escapeHtml(e.name)}: ${statusText}">` +
        `<strong style="font-weight:700;">${dot} ${escapeHtml(e.name)}</strong>` +
        `<span style="opacity:0.85;font-size:9px;">[${statusText}]</span>` +
        `${tierBadgeHtml}${activeBadge}</span>`;
    }).join("");

    // 統計
    const totalReqs = (node.engines || []).reduce((s, e) => s + (e.total_requests || 0), 0);
    const failedReqs = (node.engines || []).reduce((s, e) => s + (e.failed_requests || 0), 0);
    const successReqs = Math.max(0, totalReqs - failedReqs);
    const successRate = totalReqs > 0 ? ((successReqs / totalReqs) * 100).toFixed(1) : "100.0";
    const successBadge = totalReqs > 0
      ? `<span title="リクエスト成功率 (${successReqs}/${totalReqs}件)" style="color:${failedReqs > 0 ? '#faa61a' : '#23a55a'};font-weight:700;">🎯 ${successRate}%</span>`
      : `<span style="color:var(--text-dim);">🎯 --%</span>`;
    const lastLatency = node.last_latency_ms ? `${node.last_latency_ms}ms` : '--';
    const priorityLabel = node.priority === 1
      ? '<span style="color:#a8ff78;font-weight:600;">GPU 最優先</span>'
      : (isVolunteer ? '<span style="color:#50e6ff;font-weight:600;">ボランティア</span>' : '通常 CPU');

    // セマフォ合計稼働スロット
    const totalActive = (node.engines || []).reduce((s, e) => s + (e.active_count || 0), 0);
    const maxConcurrent = node.max_concurrent || 2;
    const semSlotLabel = totalActive > 0
      ? `<span style="background:rgba(80,230,255,0.2);color:#50e6ff;padding:1px 6px;border-radius:4px;font-weight:700;">実行中: ${totalActive} / ${maxConcurrent}並列</span>`
      : `<span>上限: ${maxConcurrent}並列</span>`;

    // アクションボタン (再起動・完全再構成・キック)
    let actionButtons = '';
    if (!isMaster && !isVolunteer && nodeIp) {
      const restartBtn = `<button onclick="triggerWorkerRestart('${escapeHtml(nodeIp)}', this)" 
           title="ワーカーの全TTSエンジンおよびAgentコンテナを再起動します (ドレイン・待機あり)"
           style="font-size:10px;padding:3px 8px;border-radius:5px;border:1px solid rgba(250,166,26,0.5);
                  background:rgba(250,166,26,0.15);color:#ffcc66;cursor:pointer;font-weight:600;
                  transition:all 0.2s;"
           onmouseover="this.style.background='rgba(250,166,26,0.4)';this.style.color='white'"
           onmouseout="this.style.background='rgba(250,166,26,0.15)';this.style.color='#ffcc66'">
           ⚡ 再起動
         </button>`;
      const updateBtn = node.is_healthy
        ? `<button onclick="triggerWorkerUpdate('${escapeHtml(nodeIp)}', this, true)" 
             title="Masterから最新の構成ファイル・モデルを自動取得し、コンテナを再ビルド・再起動します"
             style="font-size:10px;padding:3px 8px;border-radius:5px;border:1px solid rgba(88,101,242,0.4);
                    background:rgba(88,101,242,0.15);color:#50e6ff;cursor:pointer;font-weight:600;
                    transition:all 0.2s;"
             onmouseover="this.style.background='rgba(88,101,242,0.4)';this.style.color='white'"
             onmouseout="this.style.background='rgba(88,101,242,0.15)';this.style.color='#50e6ff'">
             🔄 完全再構成
           </button>`
        : '';
      actionButtons = `${restartBtn} ${updateBtn}`;
    }

    if (!isMaster) {
      const targetParam = node.id || nodeIp;
      const kickBtn = `<button onclick="kickWorkerNode('${escapeHtml(targetParam)}', '${escapeHtml(nodeIp)}', this)" 
           title="このWorkerノードを切断・除外します"
           style="font-size:10px;padding:3px 8px;border-radius:5px;border:1px solid rgba(231,76,60,0.4);
                  background:rgba(231,76,60,0.15);color:#ff6b6b;cursor:pointer;font-weight:600;
                  transition:all 0.2s;"
           onmouseover="this.style.background='rgba(231,76,60,0.4)';this.style.color='white'"
           onmouseout="this.style.background='rgba(231,76,60,0.15)';this.style.color='#ff6b6b'">
           🔌 切断
         </button>`;
      actionButtons = `${actionButtons} ${kickBtn}`.trim();
    }

    // レイテンシトラッカーからの実測平均推論ms
    const workerLatencyStats = (typeof latestMetricsData !== 'undefined' && latestMetricsData?.latency?.workers) ? latestMetricsData.latency.workers : {};
    let realSynthLabel = lastLatency;
    const resolvedHostname = workerHostDisplay || cleanCandidate || "";
    for (const [wLbl, wStat] of Object.entries(workerLatencyStats)) {
      if ((resolvedHostname && wLbl.includes(resolvedHostname)) || (rawHostname && wLbl.includes(rawHostname)) || (node.id && wLbl.includes(node.id)) || (isMaster && (wLbl.includes("Master") || wLbl.includes("local")))) {
        realSynthLabel = `<span style="color:#50e6ff;font-weight:700;" title="直近実測TTS合成速度">${wStat.avg_synthesis_ms}ms</span>`;
        break;
      }
    }

    // COEIROINK RAMDisk 常駐モデル一覧の可視化
    const hasCoeiroink = (node.engines || []).some(e => e.name === 'coeiroink');
    let ramModels = specs.ram_models || specs.active_models || [];
    if (!ramModels || ramModels.length === 0) {
      for (const e of (node.engines || [])) {
        if (e.specs?.ram_models && e.specs.ram_models.length > 0) {
          ramModels = e.specs.ram_models;
          break;
        }
      }
    }

    let coeiroinkRamSection = '';
    if (hasCoeiroink) {
      // ディレクトリ名とUUIDの重複を排除し、一意なモデル情報に集約
      const uniqueModelsMap = new Map();
      (Array.isArray(ramModels) ? ramModels : []).forEach(m => {
        if (!m) return;
        const str = String(m).trim();
        let key = str;
        let label = str;
        let isPinned = false;

        if (str.includes('ginga') || str.includes('d312d0fb')) {
          key = 'ginga';
          label = '銀河 (v2.2.0)';
          isPinned = true;
        } else if (str.includes('lilin') || str.includes('cb11bdbd')) {
          key = 'lilin';
          label = 'リリン (v2.1.0)';
          isPinned = true;
        } else if (str.includes('kanae') || str.includes('d41bcbd9')) {
          key = 'kanae';
          label = 'カナエ (v2.1.0)';
          isPinned = true;
        } else {
          const parts = str.split('_');
          const clean = parts[parts.length - 1];
          key = clean.toLowerCase();
          label = clean;
        }

        if (!uniqueModelsMap.has(key)) {
          uniqueModelsMap.set(key, { label, isPinned, original: str });
        }
      });

      const uniqueModels = Array.from(uniqueModelsMap.values());

      if (uniqueModels.length > 0) {
        const chips = uniqueModels.map(item => {
          const icon = item.isPinned ? '📌' : '💾';
          return `<span style="background:rgba(80,230,255,0.12);border:1px solid rgba(80,230,255,0.25);color:#50e6ff;padding:1px 5px;border-radius:4px;font-size:10px;white-space:nowrap;" title="${escapeHtml(item.original)}">${icon} ${escapeHtml(item.label)}</span>`;
        }).join(" ");

        coeiroinkRamSection = `
          <div style="font-size:11px;margin-top:4px;padding:4px 8px;background:rgba(0,0,0,0.25);border-radius:6px;border:1px solid rgba(80,230,255,0.15);">
            <div style="display:flex;justify-content:space-between;color:var(--text-dim);margin-bottom:3px;font-size:10px;">
              <span>⚡ COEIROINK RAMDisk 常駐 (${uniqueModels.length}件):</span>
              <span style="color:#23a55a;font-weight:600;">Tier 1/2 高速</span>
            </div>
            <div style="display:flex;flex-wrap:wrap;gap:4px;">${chips}</div>
          </div>
        `;
      } else if (node.is_healthy && usedEngines.some(e => e.name === "coeiroink")) {
        coeiroinkRamSection = `
          <div style="font-size:11px;margin-top:4px;padding:4px 8px;background:rgba(240,71,71,0.12);border-radius:6px;border:1px solid rgba(240,71,71,0.3);">
            <div style="display:flex;align-items:center;gap:6px;color:#ff7878;font-size:10px;font-weight:600;">
              <span>⚠️ COEIROINK RAMDisk 常駐: なし (Tier 3 低速フォールバック中)</span>
            </div>
          </div>
        `;
      }
    }

    // Agent生存中かつ一部/全エンジン停止時のアシスト通知
    const engineNotice = (isAgentOnline && stoppedEnginesCount > 0)
      ? `<div style="font-size:10px;color:#faa61a;background:rgba(250,166,26,0.1);border:1px solid rgba(250,166,26,0.3);padding:4px 8px;border-radius:5px;display:flex;align-items:center;gap:5px;margin-top:2px;">
           <span>ℹ️ Agent はオンラインですが、${stoppedEnginesCount === usedEngines.length ? '全TTSエンジンが停止中' : '一部エンジンが停止中'}です (スリープ待機またはオフライン)。</span>
         </div>`
      : '';

    const card = document.createElement("div");
    const borderColor = node.draining
      ? 'rgba(250,166,26,0.6)'
      : !isAgentOnline
        ? 'rgba(240,71,71,0.45)'
        : (runningEnginesCount === usedEngines.length && usedEngines.length > 0)
          ? 'rgba(88,101,242,0.4)'
          : 'rgba(250,166,26,0.4)';

    card.style.cssText = `
      background:rgba(0,0,0,0.28);
      padding:14px 16px;
      border-radius:10px;
      border:1px solid ${borderColor};
      display:flex;flex-direction:column;gap:6px;
      transition:border-color 0.3s;
    `;

    card.innerHTML = `
      <div style="font-weight:700;font-size:13px;display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
        <span>${icon}</span>
        <span>${escapeHtml(nodeName)}</span>
        ${typeBadge}
        ${ownerBadge}
        ${agentVersion ? `<span style="font-size:9px;color:var(--text-dim);background:rgba(255,255,255,0.06);padding:1px 5px;border-radius:4px;">v${escapeHtml(agentVersion)}</span>` : ''}
      </div>
      <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
        ${agentBadge}
        ${engineSummaryBadge}
        ${actionButtons}
      </div>
      <div style="font-size:11px;color:var(--text-muted);display:grid;grid-template-columns:1fr 1fr;gap:4px 8px;background:rgba(0,0,0,0.22);padding:7px 10px;border-radius:6px;margin:2px 0;">
        <div>ホスト: <strong style="color:var(--text-normal);">${escapeHtml(workerHostDisplay)}</strong></div>
        <div>所有者: <strong style="color:${ownerName ? '#50e6ff' : 'var(--text-dim)'};">${escapeHtml(ownerName || (isMaster ? "ホスト" : "未設定"))}${ownerUserId ? ` <span style="font-size:10px;color:var(--text-dim);font-weight:normal;">(${ownerUserId})</span>` : ''}</strong></div>
        <div>OS: <strong style="color:var(--text-normal);">${escapeHtml(workerOsDisplay)}</strong></div>
        <div>Docker: <strong style="color:var(--text-normal);">${escapeHtml(workerDockerDisplay)}</strong></div>
        <div>接続: <strong style="color:var(--text-normal);font-family:monospace;">${escapeHtml(nodeIp || '-')}</strong></div>
      </div>
      ${node.url ? `<div style="font-family:monospace;font-size:10px;color:var(--text-dim);background:rgba(0,0,0,0.15);padding:2px 8px;border-radius:4px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${escapeHtml(node.url)}">${escapeHtml(node.url)}</div>` : ''}
      <div style="display:flex;justify-content:space-between;align-items:center;font-size:11px;color:var(--text-dim);">
        <span>優先度: ${priorityLabel}</span>
        ${semSlotLabel}
      </div>
      ${resourceSection}
      <div style="display:flex;justify-content:space-between;font-size:11px;color:var(--text-dim);border-top:1px solid rgba(255,255,255,0.05);padding-top:6px;margin-top:2px;">
        <span>累計: <strong>${totalReqs}</strong>件</span>
        <span>成功率: ${successBadge}</span>
        <span>実測推論: <strong>${realSynthLabel}</strong></span>
        <span>HB: ${node.last_heartbeat_ago != null ? Math.round(node.last_heartbeat_ago)+'s前' : '--'}</span>
      </div>
      <div style="display:flex;flex-wrap:wrap;gap:2px;margin-top:2px;">${engineBadges}</div>
      ${engineStateControlHtml(node.id, engines)}
      ${!isMaster ? `
        <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;font-size:11px;background:rgba(0,0,0,0.22);padding:5px 8px;border-radius:6px;border:1px solid rgba(80,230,255,0.2);margin:4px 0;">
          <span style="color:#50e6ff;font-weight:600;display:flex;align-items:center;gap:4px;">💤 エンジン自動停止 (スリープ):</span>
          <div style="display:flex;align-items:center;gap:4px;">
            ${idlePolicyControlHtml(node.id)}
          </div>
        </div>
      ` : ''}
      ${engineNotice}
      ${coeiroinkRamSection}
    `;
    container.appendChild(card);
    } catch (err) {
      console.error("Worker node render error:", err);
    }
  });
  setTimeout(renderAllWorkerSparklines, 50);
  applyNodeSettingsToControls();
}

// --- エンジンごとの 使う / 一時停止 / 削除 (管理者またはワーカーの所有者) ---
const ENGINE_LABELS = { voicevox: "VOICEVOX", sharevox: "SHAREVOX", coeiroink: "COEIROINK" };

function engineStateControlHtml(nodeKey, engines) {
  const k = escapeHtml(nodeKey);
  // イメージを消せるのは Worker Agent が管理しているエンジンだけ
  const canRemove = nodeKey !== "local_master" && !nodeKey.startsWith("volunteer_");
  const rows = engines.filter(e => ENGINE_LABELS[e.name]).map(e => {
    const state = e.engine_state || "enabled";
    const option = (value, label) => `<option value="${value}"${state === value ? " selected" : ""}>${label}</option>`;
    return `
      <label style="display:flex;align-items:center;justify-content:space-between;gap:6px;">
        <span>${ENGINE_LABELS[e.name]}</span>
        <select class="form-input engine-state-select" data-node-key="${k}" data-engine="${e.name}" data-current="${state}"
          onchange="changeEngineState(this)" aria-label="${ENGINE_LABELS[e.name]} の使用" style="padding:2px 6px;font-size:11px;width:auto;cursor:pointer;">
          ${option("enabled", "使う")}${option("paused", "一時停止")}${canRemove ? option("removed", "削除") : ""}
        </select>
      </label>`;
  }).join("");
  if (!rows) return "";
  return `
    <div style="font-size:11px;background:rgba(0,0,0,0.22);padding:5px 8px;border-radius:6px;border:1px solid rgba(80,230,255,0.2);margin:4px 0;display:flex;flex-direction:column;gap:3px;">
      <span style="color:#50e6ff;font-weight:600;">🎚️ 使うエンジン:</span>
      ${rows}
    </div>`;
}

async function changeEngineState(sel) {
  const { nodeKey, engine, current } = sel.dataset;
  const state = sel.value;
  const label = ENGINE_LABELS[engine];
  const messages = [];
  sel.blur(); // 一覧の自動更新を再開する
  if (!window.APP_IS_LOGGED_IN) {
    sel.value = current;
    showToast("変更するには Discord でログイン（管理者またはこの Worker の所有者）してください", "error");
    return;
  }
  if (state === "removed") {
    messages.push(`${label} のコンテナと Docker イメージを、この Worker から削除します。声のモデルは残ります。もう一度使うときは、ダウンロードやビルドに時間がかかることがあります。`);
  }
  if (current === "enabled") {
    const others = [...document.querySelectorAll(`.engine-state-select[data-engine="${engine}"]`)]
      .some(o => o !== sel && o.dataset.current === "enabled");
    if (!others) {
      messages.push(`${label} を使う Worker がなくなります。${label} の声を選んでいる人の投稿は、ほかの音声で読み上げます。`);
    }
  }
  if (messages.length && !confirm(`${messages.join("\n\n")}\n\n続けますか？`)) {
    sel.value = current;
    return;
  }
  sel.disabled = true;
  try {
    const resp = await fetch(`/api/node_settings/${encodeURIComponent(nodeKey)}/engines/${engine}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ state })
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.message || `HTTP ${resp.status}`);
    sel.dataset.current = state;
    showToast(state === "enabled"
      ? `${label} を使う設定にしました。準備ができしだい使えるようになります`
      : `${label} を${state === "removed" ? "削除" : "一時停止"}にしました。1 分ほどで Worker に反映されます`, "success");
  } catch (e) {
    sel.value = current;
    showToast(`変更できませんでした: ${e.message}`, "error");
  } finally {
    sel.disabled = false;
    loadWorkerNodes();
  }
}

// --- エンジン自動停止の設定 (クラスタ: 管理者 / ボランティア端末: 所有者) ---
window._nodeSettings = window._nodeSettings || null;
window._nodeSettingsLoadedAt = 0;

function idlePolicyControlHtml(nodeKey) {
  const k = escapeHtml(nodeKey);
  return `
    <div style="display:inline-flex;align-items:center;gap:4px;flex-wrap:wrap;" class="idle-policy-wrap" data-node-key="${k}">
      <select class="form-input idle-policy-select" data-node-key="${k}" onchange="onIdlePolicyChange(this)" style="padding:2px 6px;font-size:11px;width:auto;cursor:pointer;">
        <option value="default">既定 (Worker の設定値)</option>
        <option value="never">停止しない (常時待機)</option>
        <option value="15">15分</option>
        <option value="30">30分</option>
        <option value="60">1時間</option>
        <option value="120">2時間</option>
        <option value="custom">カスタム…</option>
      </select>
      <input type="number" class="form-input idle-policy-custom" data-node-key="${k}" min="5" max="240" step="1" hidden
        onchange="triggerSaveIdlePolicy('${k}', this)" style="padding:2px 6px;font-size:11px;width:60px;" placeholder="分">
      <button type="button" class="btn btn-sm idle-save-btn" data-node-key="${k}" onclick="triggerSaveIdlePolicy('${k}', this)" style="padding:2px 8px;font-size:11px;background:rgba(80,230,255,0.15);border:1px solid rgba(80,230,255,0.4);color:#50e6ff;cursor:pointer;border-radius:4px;font-weight:600;display:inline-flex;align-items:center;gap:3px;" title="この設定を保存します">
        💾 保存
      </button>
      <span class="idle-save-status" data-node-key="${k}" style="font-size:10px;margin-left:2px;display:none;"></span>
    </div>
  `;
}

async function applyNodeSettingsToControls(force = false) {
  const selects = document.querySelectorAll(".idle-policy-select");
  if (selects.length === 0) return;
  if (force || !window._nodeSettings || Date.now() - window._nodeSettingsLoadedAt > 30000) {
    try {
      const resp = await fetch("/api/node_settings");
      if (!resp.ok) return;
      window._nodeSettings = (await resp.json()).settings || {};
      window._nodeSettingsLoadedAt = Date.now();
    } catch (e) {
      return;
    }
  }
  document.querySelectorAll(".idle-policy-select").forEach(sel => {
    const key = sel.dataset.nodeKey;
    const st = window._nodeSettings[key];
    const custom = sel.parentElement ? sel.parentElement.querySelector(`.idle-policy-custom[data-node-key="${CSS.escape(key)}"]`) : null;
    // ユーザーが入力を操作中の場合は上書きしない
    if (document.activeElement === sel || (custom && document.activeElement === custom)) return;
    let value = "default";
    if (st && st.idle_policy === "never") value = "never";
    else if (st && st.idle_policy === "minutes") {
      value = ["15", "30", "60", "120"].includes(String(st.idle_minutes)) ? String(st.idle_minutes) : "custom";
      if (custom && value === "custom") custom.value = st.idle_minutes;
    }
    sel.value = value;
    if (custom) custom.hidden = value !== "custom";
  });
}

function onIdlePolicyChange(sel) {
  const key = sel.dataset.nodeKey;
  const parent = sel.closest(".idle-policy-wrap") || sel.parentElement;
  const custom = parent.querySelector(`.idle-policy-custom[data-node-key="${CSS.escape(key)}"]`);
  if (sel.value === "custom") {
    if (custom) {
      custom.hidden = false;
      custom.focus();
    }
    return;
  }
  if (custom) custom.hidden = true;
  triggerSaveIdlePolicy(key, sel);
}

async function triggerSaveIdlePolicy(nodeKey, triggerEl) {
  const parent = triggerEl ? (triggerEl.closest(".idle-policy-wrap") || triggerEl.parentElement) : document.querySelector(`.idle-policy-wrap[data-node-key="${CSS.escape(nodeKey)}"]`);
  if (!parent) return;
  const sel = parent.querySelector(`.idle-policy-select[data-node-key="${CSS.escape(nodeKey)}"]`);
  const custom = parent.querySelector(`.idle-policy-custom[data-node-key="${CSS.escape(nodeKey)}"]`);
  if (!sel) return;

  let policy = sel.value;
  let mins = 15;
  if (policy === "custom") {
    policy = "minutes";
    mins = custom ? parseInt(custom.value, 10) : 15;
  } else if (policy === "never" || policy === "default") {
    mins = 15;
  } else {
    mins = parseInt(policy, 10) || 15;
    policy = "minutes";
  }

  if (document.activeElement === sel || document.activeElement === custom) document.activeElement.blur(); // 一覧の自動更新を再開する
  await saveIdlePolicy(nodeKey, policy, mins, triggerEl);
}
window.triggerSaveIdlePolicy = triggerSaveIdlePolicy;

async function saveIdlePolicy(nodeKey, policy, minutes, originEl) {
  const mins = parseInt(minutes, 10);
  if (policy === "minutes" && (!(mins >= 5) || mins > 240)) {
    showToast("待機時間は 5〜240 分で指定してください", "error");
    return;
  }

  const parent = originEl ? (originEl.closest(".idle-policy-wrap") || originEl.parentElement) : document.querySelector(`.idle-policy-wrap[data-node-key="${CSS.escape(nodeKey)}"]`);
  const btn = parent ? parent.querySelector(".idle-save-btn") : null;
  const statusEl = parent ? parent.querySelector(".idle-save-status") : null;

  if (!window.APP_IS_LOGGED_IN) {
    showToast("設定を保存するには Discord でログイン（管理者またはノード所有者）してください", "error");
    if (statusEl) {
      statusEl.style.display = "inline";
      statusEl.style.color = "#ff6b6b";
      statusEl.textContent = "⚠️ ログインが必要";
      setTimeout(() => { if (statusEl) statusEl.style.display = "none"; }, 4000);
    }
    return;
  }

  if (btn) {
    btn.disabled = true;
    btn.innerHTML = `⏳ 保存中...`;
  }
  if (statusEl) {
    statusEl.style.display = "inline";
    statusEl.style.color = "#50e6ff";
    statusEl.textContent = "保存中...";
  }

  try {
    const resp = await fetch(`/api/node_settings/${encodeURIComponent(nodeKey)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ idle_policy: policy, idle_minutes: mins || 15 })
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.message || `HTTP ${resp.status}`);
    window._nodeSettings = window._nodeSettings || {};
    window._nodeSettings[nodeKey] = Object.assign({}, window._nodeSettings[nodeKey] || {}, { idle_policy: policy, idle_minutes: mins || 15 });
    showToast("エンジン自動停止の設定を保存しました", "success");
    if (btn) {
      btn.innerHTML = `✅ 保存済`;
      btn.style.borderColor = "rgba(46,204,113,0.6)";
      btn.style.color = "#2ecc71";
    }
    if (statusEl) {
      statusEl.style.color = "#2ecc71";
      statusEl.textContent = "✅ 保存完了";
    }
  } catch (e) {
    showToast(`設定の保存に失敗しました: ${e.message}`, "error");
    if (btn) {
      btn.innerHTML = `💾 保存`;
      btn.style.borderColor = "rgba(231,76,60,0.6)";
      btn.style.color = "#ff6b6b";
    }
    if (statusEl) {
      statusEl.style.color = "#ff6b6b";
      statusEl.textContent = `❌ ${e.message}`;
    }
  } finally {
    if (btn) {
      setTimeout(() => {
        btn.disabled = false;
        btn.innerHTML = `💾 保存`;
        btn.style.borderColor = "rgba(80,230,255,0.4)";
        btn.style.color = "#50e6ff";
      }, 3000);
    }
    if (statusEl) {
      setTimeout(() => {
        statusEl.style.display = "none";
      }, 4000);
    }
  }
}
window.onIdlePolicyChange = onIdlePolicyChange;
window.saveIdlePolicy = saveIdlePolicy;

async function promptEditWorkerOwner(nodeKey, currentOwner, event) {
  if (event) {
    event.stopPropagation();
    event.preventDefault();
  }
  const cleanCurrent = (currentOwner || "").trim();
  const input = prompt(`ワーカー「${nodeKey}」の所有者名を入力してください:\n(空欄にしてOKを押すと未設定に戻せます)`, cleanCurrent);
  if (input === null) return; // キャンセル

  const newOwner = input.trim();
  try {
    const resp = await fetch(`/api/node_settings/${encodeURIComponent(nodeKey)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ owner_name: newOwner })
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.message || `HTTP ${resp.status}`);

    window._nodeSettings = window._nodeSettings || {};
    window._nodeSettings[nodeKey] = Object.assign({}, window._nodeSettings[nodeKey] || {}, { owner_name: newOwner });

    showToast(`ワーカー所有者を「${newOwner || '未設定'}」に設定しました 👤`, "success");

    // 即座にワーカー一覧を再取得・再描画
    if (typeof loadWorkerNodes === "function") {
      loadWorkerNodes();
    }
  } catch (e) {
    showToast(`所有者の更新に失敗しました: ${e.message}`, "error");
  }
}
window.promptEditWorkerOwner = promptEditWorkerOwner;

// システムリソース ノード切り替え
window.currentMetricsNode = 'master';
window.switchMetricsNode = function(nodeKey) {
  window.currentMetricsNode = nodeKey;
  const tabs = document.querySelectorAll(".metrics-node-tab");
  tabs.forEach(t => {
    t.classList.remove("active");
    t.classList.add("btn-secondary");
    t.style.background = "";
    t.style.color = "";
  });
  const activeTab = document.getElementById(`metrics-tab-${nodeKey}`);
  if (activeTab) {
    activeTab.classList.add("active");
    activeTab.classList.remove("btn-secondary");
    activeTab.style.background = "#5865f2";
    activeTab.style.color = "white";
  }
  // タイトル表示の更新
  const cpuTitle = document.getElementById("metrics-cpu-title");
  const memTitle = document.getElementById("metrics-mem-title");
  const targetName = nodeKey === 'master' ? 'Primary Node (Master)' : (window._workerNodeLabels?.[nodeKey] || nodeKey);
  if (cpuTitle) cpuTitle.textContent = `🔥 ${targetName} CPU使用率推移 (%)`;
  if (memTitle) memTitle.textContent = `💾 ${targetName} 実質メモリ / VRAM推移`;

  // グラフ再描画
  if (typeof latestMetricsData !== 'undefined' && latestMetricsData) {
    renderSystemMetricsUI(latestMetricsData);
  } else if (typeof fetchSystemMetrics === 'function') {
    fetchSystemMetrics();
  }
};
window.doSwitchMetricsNode = window.switchMetricsNode;
if (window._pendingMetricsNode) {
  const pending = window._pendingMetricsNode;
  delete window._pendingMetricsNode;
  window.switchMetricsNode(pending);
}

async function triggerWorkerUpdate(workerIp, btn, full = true) {
  const orig = btn.innerHTML;
  btn.innerHTML = "⏳ 指示送信中...";
  btn.disabled = true;
  try {
    const resp = await fetch('/api/worker/update', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ip: workerIp, agent_port: 50030, full: full, update_agent: true, update_engines: true })
    });
    const data = await resp.json();
    if (data.success) {
      btn.innerHTML = "✅ 自動構築開始";
      btn.style.background = "rgba(35,165,90,0.3)";
      btn.style.color = "#a8ff78";
      if (typeof showToast === 'function') {
        showToast(`⚡ Worker (${workerIp}) へ完全再構成を指示しました。バックグラウンドでビルド・再起動が進行します。`, 'success');
      }
      setTimeout(() => { btn.innerHTML = orig; btn.style.background = ""; btn.style.color = ""; btn.disabled = false; }, 6000);
    } else {
      btn.innerHTML = "❌ 失敗";
      btn.style.background = "rgba(240,71,71,0.3)";
      btn.style.color = "#f04747";
      setTimeout(() => { btn.innerHTML = orig; btn.style.background = ""; btn.style.color = ""; btn.disabled = false; }, 4000);
    }
  } catch(e) {
    btn.innerHTML = "❌ エラー";
    setTimeout(() => { btn.innerHTML = orig; btn.style.background = ""; btn.style.color = ""; btn.disabled = false; }, 4000);
  }
}

// ===== ローリング更新 / ローリング再起動 UI 管理 =====
window._rollingPollInterval = null;

async function triggerRollingJob(action) {
  const isRestart = action === 'restart';
  const label = isRestart ? '全ワーカー再起動' : '全ワーカー一括更新';
  const confirmMsg = isRestart
    ? `全ワーカーのTTSエンジンおよびAgentコンテナを1台ずつ順次再起動しますか？\n\n・各ノードは再起動前に自動ドレイン（割当停止）され、通話中リクエストは稼働中の他ノードへ自動退避されます。\n・エンジンの健全化を確認してから次のノードへ移行します。`
    : `全ワーカーノードを1台ずつ順次ローリング更新（完全再構成）しますか？\n\n・通話中リクエストへの影響を防ぐため、1台ずつドレイン（推論隔離）して更新します。\n・各ノードの復帰とエンジン健全化を確認してから次のノードへ移行します。`;

  if (!confirm(confirmMsg)) return;

  const btnId = isRestart ? "btn-restart-all-workers" : "btn-update-all-workers";
  const btn = document.getElementById(btnId);
  const origText = btn ? btn.innerHTML : "";
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = "⏳ 指示送信中...";
  }

  try {
    const resp = await fetch('/api/worker/rolling', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: action, full: true })
    });
    const data = await resp.json();
    if (data.success) {
      if (typeof showToast === 'function') {
        showToast(`⚡ ${label}（ローリング方式）を開始しました。対象: ${data.target_count} 台`, 'success');
      }
      openRollingProgressModal(action);
    } else {
      alert(data.error || `${label}の開始に失敗しました。`);
    }
  } catch (err) {
    alert(`通信エラー: ${err.message}`);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = origText;
    }
  }
}

async function triggerWorkerRestart(workerIp, btn) {
  if (!confirm(`ワーカー (${workerIp}) の全TTSエンジンおよびAgentコンテナを再起動しますか？\n\n・実行中リクエストの完了を待機後、一時的にドレイン（割当停止）され他ノードへ自動退避されます。\n・エンジンの健全化を確認してからドレインが解除されます。`)) {
    return;
  }
  const orig = btn ? btn.innerHTML : "";
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = "⏳ 指示中...";
  }
  try {
    const resp = await fetch('/api/worker/restart', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ip: workerIp })
    });
    const data = await resp.json();
    if (data.success) {
      if (typeof showToast === 'function') {
        showToast(`⚡ Worker (${workerIp}) の安全再起動を開始しました。`, 'info');
      }
      openRollingProgressModal('restart');
    } else {
      alert(data.error || "再起動指示に失敗しました。");
    }
  } catch (err) {
    alert(`通信エラー: ${err.message}`);
  } finally {
    if (btn) {
      setTimeout(() => {
        btn.disabled = false;
        btn.innerHTML = orig;
      }, 3000);
    }
  }
}

function openRollingProgressModal(action) {
  const modal = document.getElementById("rolling-progress-modal");
  if (!modal) return;
  modal.style.display = "flex";
  const titleText = document.getElementById("rolling-modal-title-text");
  if (titleText) {
    titleText.textContent = action === 'restart' ? 'ワーカー ローリング再起動' : 'ワーカー ローリング更新';
  }
  pollRollingStatus();
  if (window._rollingPollInterval) clearInterval(window._rollingPollInterval);
  window._rollingPollInterval = setInterval(pollRollingStatus, 2500);
}

function closeRollingProgressModal(eventOrForce) {
  if (eventOrForce && eventOrForce.target && eventOrForce.target.id !== "rolling-progress-modal" && eventOrForce !== true) {
    return;
  }
  const modal = document.getElementById("rolling-progress-modal");
  if (!modal) return;
  modal.style.display = "none";
  if (window._rollingPollInterval) {
    clearInterval(window._rollingPollInterval);
    window._rollingPollInterval = null;
  }
}

async function pollRollingStatus() {
  try {
    const resp = await fetch('/api/worker/rolling/status');
    const data = await resp.json();
    const st = data.state || {};
    renderRollingStateUI(st);
  } catch (err) {
    console.warn("pollRollingStatus error:", err);
  }
}

function renderRollingStateUI(st) {
  const summaryEl = document.getElementById("rolling-status-summary");
  const ratioEl = document.getElementById("rolling-status-ratio");
  const barEl = document.getElementById("rolling-progress-bar");
  const detailEl = document.getElementById("rolling-current-detail");
  const listEl = document.getElementById("rolling-nodes-list");
  if (!summaryEl || !ratioEl || !barEl || !detailEl || !listEl) return;

  const total = st.total || 0;
  const done = st.done || 0;
  const running = !!st.running;
  const actionLabel = st.action === 'restart' ? '再起動' : '更新';

  const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;
  barEl.style.width = `${pct}%`;
  ratioEl.textContent = `${done} / ${total} 台完了 (${pct}%)`;

  if (running) {
    const cur = st.current || st.current_ip || "準備中";
    summaryEl.innerHTML = `🔄 処理中: <strong style="color:#50e6ff;">${escapeHtml(cur)}</strong> (${actionLabel})`;
    detailEl.textContent = st.current_detail ? `▶ ${st.current_detail}` : "";
    barEl.style.background = "linear-gradient(90deg, #5865f2, #00b0f4)";
  } else {
    if (st.error) {
      summaryEl.innerHTML = `❌ <span style="color:#f04747;">エラー中断: ${escapeHtml(st.error)}</span>`;
      barEl.style.background = "#f04747";
    } else if (done > 0 && done === total) {
      summaryEl.innerHTML = `✅ <span style="color:#a8ff78;">全 ${total} 台の${actionLabel}が正常に完了しました</span>`;
      barEl.style.background = "#23a55a";
    } else {
      summaryEl.innerHTML = `待機中 / 完了`;
    }
    detailEl.textContent = "";
    if (window._rollingPollInterval) {
      clearInterval(window._rollingPollInterval);
      window._rollingPollInterval = null;
    }
    if (typeof fetchSystemStats === 'function') fetchSystemStats();
  }

  // ノードリスト描画
  const results = Array.isArray(st.results) ? st.results : [];
  let html = '';
  results.forEach(r => {
    const icon = r.skipped ? '⏭️' : r.success ? '✅' : '❌';
    const color = r.skipped ? 'var(--text-muted)' : r.success ? '#a8ff78' : '#f04747';
    html += `
      <div style="display:flex;justify-content:space-between;align-items:center;background:rgba(255,255,255,0.03);padding:6px 10px;border-radius:4px;font-size:11px;">
        <span style="font-weight:600;">${icon} ${escapeHtml(r.label || r.ip)}</span>
        <span style="color:${color};font-family:monospace;">${escapeHtml(r.message || '')}</span>
      </div>`;
  });
  if (running && st.current) {
    html += `
      <div style="display:flex;justify-content:space-between;align-items:center;background:rgba(88,101,242,0.15);border:1px solid rgba(88,101,242,0.3);padding:6px 10px;border-radius:4px;font-size:11px;">
        <span style="font-weight:600;color:#50e6ff;">⏳ ${escapeHtml(st.current)} (${escapeHtml(st.current_ip || '')})</span>
        <span style="color:#a8ff78;font-size:10px;">${escapeHtml(st.current_detail || '進行中...')}</span>
      </div>`;
  }
  listEl.innerHTML = html || '<div style="color:var(--text-dim);font-size:11px;text-align:center;padding:8px;">対象ノード待機中...</div>';
}

async function triggerWorkerUpdateAll() {
  return triggerRollingJob('update');
}


function copyToClipboard(elementId, btn) {
  const el = document.getElementById(elementId);
  if (!el) return;
  const text = el.textContent || el.innerText;
  navigator.clipboard.writeText(text).then(() => {
    const orig = btn.innerHTML;
    btn.innerHTML = "✅ コピー完了！";
    btn.style.background = "#23a55a";
    btn.style.color = "white";
    setTimeout(() => {
      btn.innerHTML = orig;
      btn.style.background = "";
      btn.style.color = "";
    }, 2000);
  }).catch(err => {
    console.error("Clipboard copy failed:", err);
  });
}

function renderTtsUsage(usage) {
  const monthBadge = document.getElementById("tts-month-badge");
  if (monthBadge && usage.month) {
    monthBadge.textContent = `${usage.month} 集計`;
  }
  const monthBadgeLocal = document.getElementById("tts-month-badge-local");
  if (monthBadgeLocal && usage.month) {
    monthBadgeLocal.textContent = `${usage.month} 集計`;
  }

  // Azure
  const azure = usage.azure || { characters: 0, limit: 500000, requests: 0 };
  const azureChars = azure.characters || 0;
  const azureLimit = azure.limit || 500000;
  const azurePct = Math.min(100, (azureChars / azureLimit) * 100);
  const azureRemaining = Math.max(0, azureLimit - azureChars);

  const azureText = document.getElementById("azure-usage-text");
  const azureFill = document.getElementById("azure-progress-fill");
  const azureReqs = document.getElementById("azure-requests-text");
  const azureRem = document.getElementById("azure-remaining-text");

  if (azureText) azureText.textContent = `${azureChars.toLocaleString()} / ${azureLimit.toLocaleString()} 文字 (${azurePct.toFixed(1)}%)`;
  if (azureFill) {
    azureFill.style.width = `${azurePct}%`;
    if (azurePct >= 90) {
      azureFill.style.background = "linear-gradient(90deg, #ff4757, #ff6b81)";
    } else if (azurePct >= 70) {
      azureFill.style.background = "linear-gradient(90deg, #ffa502, #eccc68)";
    } else {
      azureFill.style.background = "linear-gradient(90deg, #0078d4, #50e6ff)";
    }
  }
  if (azureReqs) azureReqs.textContent = `リクエスト: ${azure.requests || 0}回`;
  if (azureRem) azureRem.textContent = `残り無料枠: ${azureRemaining.toLocaleString()}文字`;

  // Google (無料枠の95% = 950,000文字を上限ガード)
  const google = usage.google || { characters: 0, limit: 1000000, requests: 0 };
  const googleChars = google.characters || 0;
  const googleSafeLimit = 950000; // 95%上限ガード
  const googlePct = Math.min(100, (googleChars / googleSafeLimit) * 100);
  const googleRemaining = Math.max(0, googleSafeLimit - googleChars);

  const googleText = document.getElementById("google-usage-text");
  const googleFill = document.getElementById("google-progress-fill");
  const googleReqs = document.getElementById("google-requests-text");
  const googleRem = document.getElementById("google-remaining-text");

  if (googleText) googleText.textContent = `${googleChars.toLocaleString()} / ${googleSafeLimit.toLocaleString()} 文字 (${googlePct.toFixed(1)}%)`;
  if (googleFill) {
    googleFill.style.width = `${googlePct}%`;
    if (googlePct >= 95) {
      googleFill.style.background = "linear-gradient(90deg, #ff4757, #ff6b81)";
    } else if (googlePct >= 75) {
      googleFill.style.background = "linear-gradient(90deg, #ffa502, #eccc68)";
    } else {
      googleFill.style.background = "linear-gradient(90deg, #ea4335, #fbbc05)";
    }
  }
  if (googleReqs) googleReqs.textContent = `リクエスト: ${google.requests || 0}回`;
  if (googleRem) googleRem.textContent = `残り安全枠: ${googleRemaining.toLocaleString()}文字 (95%到達でVOICEVOXへ自動切替)`;

  // Edge-TTS (完全無料クラウド・無制限)
  const edge = usage.edge || { characters: 0, requests: 0 };
  const edgeChars = edge.characters || 0;
  const edgeReqs = edge.requests || 0;
  const edgeText = document.getElementById("edge-usage-text");
  const edgeReqsEl = document.getElementById("edge-requests-text");
  if (edgeText) edgeText.textContent = `${edgeChars.toLocaleString()} 文字合成 (${edgeReqs.toLocaleString()}回)`;
  if (edgeReqsEl) edgeReqsEl.textContent = `リクエスト: ${edgeReqs.toLocaleString()}回 (完全無料・APIキー不要)`;

  // VOICEVOX (完全ローカル・無制限)
  const voicevox = usage.voicevox || { characters: 0, requests: 0 };
  const vvChars = voicevox.characters || 0;
  const vvReqs = voicevox.requests || 0;
  const vvText = document.getElementById("voicevox-usage-text");
  const vvReqsEl = document.getElementById("voicevox-requests-text");
  if (vvText) vvText.textContent = `${vvChars.toLocaleString()} 文字合成 (${vvReqs.toLocaleString()}回)`;
  if (vvReqsEl) vvReqsEl.textContent = `リクエスト: ${vvReqs.toLocaleString()}回 (完全無料・無制限)`;

  // SHAREVOX (完全ローカル)
  const sharevox = usage.sharevox || { characters: 0, requests: 0 };
  const svChars = sharevox.characters || 0;
  const svReqs = sharevox.requests || 0;
  const svText = document.getElementById("sharevox-usage-text");
  const svReqsEl = document.getElementById("sharevox-requests-text");
  if (svText) svText.textContent = `${svChars.toLocaleString()} 文字合成 (${svReqs.toLocaleString()}回)`;
  if (svReqsEl) svReqsEl.textContent = `リクエスト: ${svReqs.toLocaleString()}回 (直列化ロックでCPU安定稼働)`;

  // COEIROINK (完全ローカル)
  const coeiroink = usage.coeiroink || { characters: 0, requests: 0 };
  const ciChars = coeiroink.characters || 0;
  const ciReqs = coeiroink.requests || 0;
  const ciText = document.getElementById("coeiroink-usage-text");
  const ciReqsEl = document.getElementById("coeiroink-requests-text");
  if (ciText) ciText.textContent = `${ciChars.toLocaleString()} 文字合成 (${ciReqs.toLocaleString()}回)`;
  if (ciReqsEl) ciReqsEl.textContent = `リクエスト: ${ciReqs.toLocaleString()}回 (高品質AI音声)`;

  // ⚡ スマートパーツキャッシュ節約 (クラウド / ローカル完全分離)
  const savings = usage.savings || {
    saved_characters: 0,
    hits: 0,
    hit_rate_percent: 0.0,
    cloud: { saved_characters: 0, hits: 0, hit_rate_percent: 0.0 },
    local: { saved_characters: 0, hits: 0, hit_rate_percent: 0.0 }
  };

  // 1. ☁️ クラウドTTS スマートパーツキャッシュ節約
  const cloud = savings.cloud || { saved_characters: 0, hits: 0, hit_rate_percent: 0.0 };
  const cloudSaved = cloud.saved_characters || 0;
  const cloudHits = cloud.hits || 0;
  const cloudRate = cloud.hit_rate_percent || 0.0;

  const cloudBadge = document.getElementById("savings-cloud-badge");
  const cloudFill = document.getElementById("savings-cloud-fill");
  const cloudHitsEl = document.getElementById("savings-cloud-hits");
  const cloudSavedEl = document.getElementById("savings-cloud-saved");

  if (cloudBadge) cloudBadge.textContent = `当月節約 ${cloudSaved.toLocaleString()} 文字 (ヒット率 ${cloudRate.toFixed(1)}%)`;
  if (cloudFill) cloudFill.style.width = `${Math.min(100, cloudRate)}%`;
  if (cloudHitsEl) cloudHitsEl.textContent = `当月ヒット: ${cloudHits.toLocaleString()}回`;
  if (cloudSavedEl) cloudSavedEl.textContent = `当月節約: ${cloudSaved.toLocaleString()}文字`;

  // 2. 💻 ローカルTTS スマートパーツキャッシュ節約
  const local = savings.local || { saved_characters: 0, hits: 0, hit_rate_percent: 0.0 };
  const localSaved = local.saved_characters || 0;
  const localHits = local.hits || 0;
  const localRate = local.hit_rate_percent || 0.0;

  const localBadge = document.getElementById("savings-local-badge");
  const localFill = document.getElementById("savings-local-fill");
  const localHitsEl = document.getElementById("savings-local-hits");
  const localSavedEl = document.getElementById("savings-local-saved");

  if (localBadge) localBadge.textContent = `当月節約 ${localSaved.toLocaleString()} 文字 (ヒット率 ${localRate.toFixed(1)}%)`;
  if (localFill) localFill.style.width = `${Math.min(100, localRate)}%`;
  if (localHitsEl) localHitsEl.textContent = `当月ヒット: ${localHits.toLocaleString()}回`;
  if (localSavedEl) localSavedEl.textContent = `当月節約: ${localSaved.toLocaleString()}文字`;
}

// --- 📈 ホスト & Bot本体 リソース推移 (30秒間隔) & ワーカー推移スパークライン ---

let systemMetricsTimer = null;
let latestMetricsData = null;

const HOST_BOT_CPU_SERIES = [
  { key: "host", label: "ホスト全体", color: "#95a5a6", dashed: true, width: 2 },
  { key: "bot", label: "Bot本体", color: "#5865f2", dashed: false, width: 2.5 }
];

const HOST_BOT_MEM_SERIES = [
  { key: "host", label: "ホスト全体", color: "#95a5a6", dashed: true, width: 2 },
  { key: "bot", label: "Bot本体", color: "#5865f2", dashed: false, width: 2.5 }
];

function startSystemMetricsPolling() {
  fetchSystemMetrics();
  if (systemMetricsTimer) return;
  systemMetricsTimer = setInterval(fetchSystemMetrics, 30000);
}

function stopSystemMetricsPolling() {
  if (systemMetricsTimer) {
    clearInterval(systemMetricsTimer);
    systemMetricsTimer = null;
  }
}

async function fetchSystemMetrics() {
  if (document.hidden) return;
  try {
    const url = currentGuildId ? `/api/system/metrics?guild_id=${encodeURIComponent(currentGuildId)}` : "/api/system/metrics";
    const res = await fetch(url, { cache: "no-store" });
    if (res.status === 403) {
      stopSystemMetricsPolling();
      return;
    }
    if (!res.ok) return;
    const data = await res.json();
    latestMetricsData = data;
    renderSystemMetricsUI(data);
    // 「稼働状況」の表示中だけ /api/stats も更新する (ほかのページでの二重更新・無駄な通信を防ぐ)
    if (currentGuildId && isSubtabVisible("system")) loadStats(currentGuildId);
  } catch (e) {
    console.error("Failed to fetch system metrics:", e);
  }
}

function renderSystemMetricsUI(data) {
  if (!data) return;

  const status = data.status || {};
  const history = data.history || [];

  // 1. 稼働モードバッジ (適応型並列制御)
  const badgeMode = document.getElementById("metrics-concurrency-badge");
  if (badgeMode) {
    if (status.mode === "parallel") {
      badgeMode.textContent = "⚡ 並列合成モード (最大2並列)";
      badgeMode.style.background = "#3ba55c";
    } else if (status.mode === "serial") {
      badgeMode.textContent = "⚠️ 直列合成モード (CPU高負荷 1並列)";
      badgeMode.style.background = "#faa61a";
    } else if (status.mode === "cloud_fallback") {
      badgeMode.textContent = "🛡️ Edge-TTS退避モード (CPU危険域)";
      badgeMode.style.background = "#ed4245";
    } else {
      badgeMode.textContent = "⚡ 並列合成モード";
      badgeMode.style.background = "#3ba55c";
    }
  }

  // 2. 合成スロット稼働バッジ
  const badgeSlots = document.getElementById("metrics-active-slots-badge");
  if (badgeSlots) {
    const maxSlots = status.mode === "serial" ? 1 : 2;
    badgeSlots.textContent = `合成中: ${status.active_synthesis || 0} / ${maxSlots}`;
  }

  // 3. 最終更新時刻 & 稼働ステータスバッジ
  const lastUpdatedEl = document.getElementById("host-metrics-last-updated");
  if (lastUpdatedEl) {
    const now = new Date();
    lastUpdatedEl.textContent = `更新: ${now.toLocaleTimeString()}`;
  }
  const statusBadge = document.getElementById("host-metrics-status-badge");
  if (statusBadge) {
    const hostCpu = status.host_cpu || 0;
    if (hostCpu >= 85) {
      statusBadge.textContent = "⚠️ 高負荷 (85%超過)";
      statusBadge.style.background = "rgba(237,66,69,0.2)";
      statusBadge.style.color = "#ed4245";
      statusBadge.style.borderColor = "rgba(237,66,69,0.5)";
    } else if (hostCpu >= 70) {
      statusBadge.textContent = "⚠️ 注意 (70%超過)";
      statusBadge.style.background = "rgba(250,166,26,0.2)";
      statusBadge.style.color = "#faa61a";
      statusBadge.style.borderColor = "rgba(250,166,26,0.5)";
    } else {
      statusBadge.textContent = "🟢 正常稼働";
      statusBadge.style.background = "rgba(35,165,90,0.18)";
      statusBadge.style.color = "#23a55a";
      statusBadge.style.borderColor = "rgba(35,165,90,0.4)";
    }
  }

  // 4. ホスト全体 & Bot本体の現在値テキスト
  const hostCpuEl = document.getElementById("host-cpu-cur");
  const botCpuEl = document.getElementById("bot-cpu-cur");
  const hostMemEl = document.getElementById("host-mem-cur");
  const botMemEl = document.getElementById("bot-mem-cur");

  const lastPt = history.length > 0 ? history[history.length - 1] : null;
  const hostCpuVal = (lastPt && lastPt.host && typeof lastPt.host.cpu_percent === "number")
    ? lastPt.host.cpu_percent.toFixed(1)
    : (typeof status.host_cpu === "number" ? status.host_cpu.toFixed(1) : "--");
  const botCpuVal = (lastPt && lastPt.bot && typeof lastPt.bot.cpu_percent === "number")
    ? lastPt.bot.cpu_percent.toFixed(1)
    : "--";

  if (hostCpuEl) hostCpuEl.textContent = `ホスト: ${hostCpuVal}%`;
  if (botCpuEl) botCpuEl.textContent = `Bot: ${botCpuVal}%`;

  if (hostMemEl && lastPt && lastPt.host) {
    const usedGb = lastPt.host.mem_used_gb != null ? `${lastPt.host.mem_used_gb} GB` : (lastPt.host.memory_used_mb ? `${(lastPt.host.memory_used_mb/1024).toFixed(1)} GB` : "-- GB");
    const totalGb = lastPt.host.mem_total_gb ? ` / ${lastPt.host.mem_total_gb} GB` : "";
    hostMemEl.textContent = `ホスト: ${usedGb}${totalGb}`;
  }
  if (botMemEl && lastPt && lastPt.bot) {
    const botMb = lastPt.bot.mem_mb ?? lastPt.bot.memory_mb;
    botMemEl.textContent = `Bot: ${botMb != null ? Math.round(botMb) + " MB" : "-- MB"}`;
  }

  // 5. 発話〜再生レイテンシ モニター描画 (Canvas描画エラーの影響を受けないよう最優先で実行)
  if (data.latency) {
    try {
      renderLatencyMonitorUI(data.latency, data.profiler);
    } catch (e) {
      console.error("Failed to render latency monitor UI:", e);
    }
  }

  // 6. グラフ描画 (ホスト全体 & Bot本体)
  try {
    renderHostBotCpuChart(history);
    renderHostBotMemoryChart(history);
  } catch (e) {
    console.warn("Skipped host/bot chart render:", e);
  }

  // 7. 分散コンピュートワーカーカード内の直近推移スパークライン描画
  try {
    renderAllWorkerSparklines();
  } catch (e) {
    console.warn("Skipped worker sparklines render:", e);
  }
}

// 分散コンピュートワーカー向け直近負荷推移スパークライン描画
function renderWorkerSparkline(canvasId, history, hasGpu) {
  const canvas = document.getElementById(canvasId);
  if (!canvas || typeof canvas.getContext !== "function") return;

  const rect = canvas.getBoundingClientRect();
  const parentW = canvas.parentElement ? canvas.parentElement.clientWidth : 0;
  // 非表示タブ内などでサイズが0の場合は描画をスキップ
  if (rect.width === 0 && rect.height === 0 && parentW === 0) return;

  const ctx = canvas.getContext("2d");
  if (!ctx) return;

  const dpr = window.devicePixelRatio || 1;
  const width = rect.width || parentW || 240;
  const height = rect.height || 52;

  canvas.width = width * dpr;
  canvas.height = height * dpr;

  ctx.save();
  ctx.scale(dpr, dpr);

  ctx.clearRect(0, 0, width, height);

  if (!history || history.length === 0) {
    ctx.fillStyle = "rgba(255, 255, 255, 0.25)";
    ctx.font = "10px sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText("推移データ蓄積中...", width / 2, height / 2);
    ctx.restore();
    return;
  }

  const padLeft = 4;
  const padRight = 4;
  const padTop = 4;
  const padBottom = 4;
  const plotW = width - padLeft - padRight;
  const plotH = height - padTop - padBottom;

  // ガイドライン (50%, 100%)
  ctx.strokeStyle = "rgba(255, 255, 255, 0.06)";
  ctx.lineWidth = 1;
  ctx.setLineDash([2, 2]);
  const y50 = padTop + plotH * 0.5;
  ctx.beginPath();
  ctx.moveTo(padLeft, y50);
  ctx.lineTo(padLeft + plotW, y50);
  ctx.stroke();
  ctx.setLineDash([]);

  // 系列描画ヘルパー
  function drawSparkSeries(key, color, widthLine) {
    const pts = [];
    const len = history.length;
    for (let i = 0; i < len; i++) {
      const val = history[i] ? history[i][key] : null;
      if (typeof val === "number") {
        const x = padLeft + (len === 1 ? plotW / 2 : (i / (len - 1)) * plotW);
        const clampedVal = Math.min(100, Math.max(0, val));
        const y = padTop + plotH - (clampedVal / 100) * plotH;
        pts.push({ x, y, val });
      }
    }
    if (pts.length < 2) {
      if (pts.length === 1) {
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.arc(pts[0].x, pts[0].y, 2.5, 0, Math.PI * 2);
        ctx.fill();
      }
      return;
    }

    ctx.strokeStyle = color;
    ctx.lineWidth = widthLine;
    ctx.beginPath();
    ctx.moveTo(pts[0].x, pts[0].y);
    for (let i = 1; i < pts.length; i++) {
      ctx.lineTo(pts[i].x, pts[i].y);
    }
    ctx.stroke();

    // 最新点に発光ドット
    const lastP = pts[pts.length - 1];
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.arc(lastP.x, lastP.y, 2, 0, Math.PI * 2);
    ctx.fill();
  }

  // 1. RAM使用率 (水色)
  drawSparkSeries("mem_percent", "#00b0f4", 1.5);
  // 2. CPU使用率 (紫青)
  drawSparkSeries("cpu_percent", "#5865f2", 1.8);
  // 3. GPU使用率 (緑、GPU搭載時のみ)
  if (hasGpu) {
    drawSparkSeries("gpu_util_percent", "#a8ff78", 1.5);
  }

  ctx.restore();
}

function renderAllWorkerSparklines() {
  if (!latestMetricsData || !latestMetricsData.workers_history) return;
  const wHist = latestMetricsData.workers_history;

  // 全ワーカーのカードキャンバスを探索
  const canvases = document.querySelectorAll("canvas[id^='worker-sparkline-']");
  canvases.forEach(cv => {
    const nodeKey = cv.dataset.nodeKey;
    const hasGpu = cv.dataset.hasGpu === "true";
    let history = [];
    if (nodeKey && wHist[nodeKey]) {
      history = wHist[nodeKey];
    } else {
      // マッチング試行
      for (const k of Object.keys(wHist)) {
        if (nodeKey && (k.includes(nodeKey) || nodeKey.includes(k))) {
          history = wHist[k];
          break;
        }
      }
    }
    renderWorkerSparkline(cv.id, history, hasGpu);
  });
}

function formatSmartWorker(rawLabel, provider) {
  if (!rawLabel) {
    const eng = (provider || "VOICEVOX").toUpperCase();
    return { machine: "PrimaryNode", engine: eng };
  }
  let str = String(rawLabel).trim();
  if (str.includes(" / ")) {
    const parts = str.split(" / ");
    return { machine: parts[0].trim(), engine: parts[1].trim() };
  }
  if (provider === "voice_clone") return { machine: str, engine: "VOICE_CLONE" };
  let machine = str || "Primary Node";
  if (str.includes("127.0.0.1") || str.toLowerCase().includes("master") || str.toLowerCase().includes("local")) {
    machine = "Primary Node";
  }

  let engine = (provider || "").toUpperCase();
  if (str.includes(":5002") || str.toLowerCase().includes("voicevox")) engine = "VOICEVOX";
  else if (str.includes(":5003") || str.toLowerCase().includes("coeiroink")) engine = "COEIROINK";
  else if (str.includes(":10101") || str.toLowerCase().includes("aivis")) engine = "AIVISSPEECH";
  else if (str.includes(":8000") || str.toLowerCase().includes("sharevox")) engine = "SHAREVOX";
  else if (!engine) engine = "VOICEVOX";

  return { machine, engine };
}

function renderLatencyMonitorUI(latencyData, profilerData) {
  if (!latencyData) return;
  const summary = latencyData.summary || {};
  const history = latencyData.history || [];
  const workerStats = latencyData.workers || latencyData.worker_stats || {};
  const profiler = profilerData || {};

  // フォールバック集計
  if ((!summary.total_count || summary.total_count === 0) && history.length > 0) {
    const totals = history.map(h => h.total_latency_ms || 0);
    const synths = history.map(h => h.synthesis_ms || 0);
    const queues = history.map(h => h.queue_wait_ms || 0);
    const discords = history.map(h => h.discord_latency_ms || 0);
    const preps = history.map(h => h.play_prep_ms || 0);
    const turnTtfses = history.map(h => (h.turn_ttfs_ms !== undefined ? h.turn_ttfs_ms : (h.ttfs_ms || h.total_latency_ms)));
    const cachedCnt = history.filter(h => h.is_cached).length;
    summary.total_count = history.length;
    summary.sample_count = history.length;
    summary.cache_hits = cachedCnt;
    summary.cache_hit_rate_percent = Math.round((cachedCnt / history.length) * 1000) / 10;
    summary.avg_total_latency_ms = Math.round(totals.reduce((a, b) => a + b, 0) / totals.length);
    summary.avg_synthesis_ms = Math.round(synths.reduce((a, b) => a + b, 0) / synths.length);
    summary.avg_queue_wait_ms = Math.round(queues.reduce((a, b) => a + b, 0) / queues.length);
    summary.avg_discord_latency_ms = Math.round(discords.reduce((a, b) => a + b, 0) / discords.length);
    summary.avg_play_prep_ms = Math.round(preps.reduce((a, b) => a + b, 0) / preps.length);
    summary.avg_turn_ttfs_ms = Math.round(turnTtfses.reduce((a, b) => a + b, 0) / turnTtfses.length);
    summary.min_total_latency_ms = Math.min(...totals);
    summary.max_total_latency_ms = Math.max(...totals);
  }

  // 1. バッジ更新
  const overallBadge = document.getElementById("latency-overall-badge");
  if (overallBadge) {
    if (!summary.total_count || summary.total_count === 0) {
      overallBadge.textContent = "⚡ 計測待機中";
      overallBadge.style.background = "#747f8d";
    } else {
      const turnAvg = (summary.avg_turn_ttfs_ms !== undefined) ? summary.avg_turn_ttfs_ms : (summary.avg_ttfs_ms || summary.avg_total_latency_ms);
      if (turnAvg < 250) {
        overallBadge.textContent = `⚡ 神速即応 (${turnAvg}ms)`;
        overallBadge.style.background = "#2ecc71";
      } else if (turnAvg < 600) {
        overallBadge.textContent = `⚡ 高速即応 (${turnAvg}ms)`;
        overallBadge.style.background = "#5865f2";
      } else if (turnAvg < 1500) {
        overallBadge.textContent = `⚠️ 通常 (${turnAvg}ms)`;
        overallBadge.style.background = "#faa61a";
      } else {
        overallBadge.textContent = `🐢 待機あり (${turnAvg}ms)`;
        overallBadge.style.background = "#ed4245";
      }
    }
  }

  const lastUpdatedEl = document.getElementById("latency-last-updated");
  if (lastUpdatedEl) {
    const now = new Date();
    lastUpdatedEl.textContent = `更新: ${now.toLocaleTimeString()}`;
  }

  // 2. KPI メーター
  const kpiTtfs = document.getElementById("lat-kpi-ttfs");
  const kpiTtfsCard = document.getElementById("lat-kpi-ttfs-card");
  const kpiTtfsBar = document.getElementById("lat-kpi-ttfs-bar");
  const kpiTtfsDetail = document.getElementById("lat-kpi-ttfs-detail");
  if (kpiTtfs) {
    const ttfsVal = (summary.avg_turn_ttfs_ms !== undefined) ? summary.avg_turn_ttfs_ms : (summary.avg_ttfs_ms || summary.avg_total_latency_ms);
    const coreVal = summary.avg_core_ttfs_ms || 0;
    const prerollVal = summary.avg_preroll_wait_ms || 0;

    kpiTtfs.textContent = (summary.total_count > 0) ? `${ttfsVal} ms` : "-- ms";

    let ttfsColor = "#50e6ff";
    if (ttfsVal < 250) ttfsColor = "#50e6ff";
    else if (ttfsVal < 600) ttfsColor = "#a8ff78";
    else if (ttfsVal < 1500) ttfsColor = "#f39c12";
    else ttfsColor = "#ed4245";

    kpiTtfs.style.color = ttfsColor;
    if (kpiTtfsBar) kpiTtfsBar.style.background = ttfsColor;
    if (kpiTtfsCard) kpiTtfsCard.style.borderColor = `${ttfsColor}40`;

    if (kpiTtfsDetail) {
      if (summary.total_count > 0 && (coreVal > 0 || prerollVal > 0)) {
        kpiTtfsDetail.innerHTML = `
          <span style="background:rgba(80,230,255,0.15);color:#50e6ff;padding:1px 5px;border-radius:3px;font-weight:600;" title="推論起因ラグ (第1チャンク合成完了)">Core: ${coreVal}ms</span>
          <span style="color:var(--text-dim);font-weight:bold;">+</span>
          <span style="background:rgba(230,126,34,0.15);color:#e67e22;padding:1px 5px;border-radius:3px;font-weight:600;" title="Adaptive Preroll待機時間 (第2チャンク合成待ち)">Preroll: ${prerollVal}ms</span>
        `;
      } else {
        kpiTtfsDetail.textContent = 'キュー待ち除外・目標 <250ms';
      }
    }
  }

  const kpiSeamless = document.getElementById("lat-kpi-seamless");
  if (kpiSeamless) {
    const sRate = (summary.underrun_free_rate_percent !== undefined) ? summary.underrun_free_rate_percent : ((summary.seamless_rate_percent !== undefined) ? summary.seamless_rate_percent : 100.0);
    kpiSeamless.textContent = (summary.total_count > 0) ? `${sRate} %` : "100 %";
    kpiSeamless.style.color = (sRate >= 98) ? "#2ecc71" : ((sRate >= 90) ? "#f1c40f" : "#ed4245");
  }

  const kpiRtf = document.getElementById("lat-kpi-rtf");
  if (kpiRtf) {
    const rtfVal = summary.avg_rtf || 0;
    if (summary.total_count > 0 && rtfVal > 0) {
      const speed = (1 / rtfVal).toFixed(1);
      kpiRtf.textContent = `${rtfVal}x (${speed}倍速)`;
      kpiRtf.style.color = (rtfVal < 0.3) ? "#50e6ff" : (rtfVal < 1.0 ? "#a8ff78" : "#f39c12");
    } else {
      kpiRtf.textContent = "-- x";
      kpiRtf.style.color = "#a8ff78";
    }
  }

  // 🛡️ 最小バッファ余裕 (Headroom) インテリジェント4段階判定
  const kpiHeadroom = document.getElementById("lat-kpi-headroom");
  const kpiHeadroomCard = document.getElementById("lat-kpi-headroom-card");
  const kpiHeadroomBar = document.getElementById("lat-kpi-headroom-bar");
  const kpiHeadroomDetail = document.getElementById("lat-kpi-headroom-detail");
  if (kpiHeadroom) {
    const hrVal = summary.avg_buffer_headroom_ms || 0;
    kpiHeadroom.textContent = (summary.total_count > 0) ? `${hrVal >= 0 ? '+' : ''}${hrVal} ms` : "+-- ms";

    let hrColor = "#2ecc71";
    let hrDetailHtml = "再生期日への先回りリード";
    if (summary.total_count > 0) {
      if (hrVal < 0) {
        hrColor = "#ed4245"; // 負値: アンダーラン/音途切れ発生
        hrDetailHtml = `<span style="color:#ed4245;font-weight:600;">⚠️ 枯渇発生 (音途切れリスク)</span>`;
      } else if (hrVal < 200) {
        hrColor = "#f1c40f"; // 僅少: ギリギリ
        hrDetailHtml = `<span style="color:#f1c40f;font-weight:600;">⚡ 余裕僅少 (&lt;200ms)</span>`;
      } else if (hrVal < 800) {
        hrColor = "#a8ff78"; // 安全圏: スムーズ
        hrDetailHtml = `<span style="color:#a8ff78;font-weight:600;">🟢 安全圏 (シームレス先行完了)</span>`;
      } else {
        hrColor = "#50e6ff"; // 潤沢: 完全シームレス
        hrDetailHtml = `<span style="color:#50e6ff;font-weight:600;">🛡️ 潤沢リード (+800ms以上)</span>`;
      }
    }
    kpiHeadroom.style.color = hrColor;
    if (kpiHeadroomBar) kpiHeadroomBar.style.background = hrColor;
    if (kpiHeadroomCard) kpiHeadroomCard.style.borderColor = `${hrColor}40`;
    if (kpiHeadroomDetail) kpiHeadroomDetail.innerHTML = hrDetailHtml;
  }

  const kpiCount = document.getElementById("lat-kpi-count");
  if (kpiCount) {
    kpiCount.textContent = `${summary.total_count || 0} 件`;
  }
  const kpiMinMax = document.getElementById("lat-kpi-minmax");
  if (kpiMinMax) {
    if (summary.total_count > 0) {
      kpiMinMax.textContent = `最速 ${summary.min_total_latency_ms}ms / 最遅 ${summary.max_total_latency_ms}ms`;
    } else {
      kpiMinMax.textContent = "最速 --ms / 最遅 --ms";
    }
  }

  // 3. 遅延内訳 (プログレスバー) - Discord → Queue → InitialSynth → Preroll → Prep (物理的整合)
  const discordMs = summary.avg_discord_latency_ms || 0;
  const queueMs = summary.avg_queue_wait_ms || 0;
  // 初動チャンクの推論時間（内訳バー物理整合用、なければ avg_synthesis_ms）
  const initialSynthMs = (summary.avg_initial_synth_ms !== undefined) ? summary.avg_initial_synth_ms : (summary.avg_synthesis_ms || 0);
  const totalSynthMs = summary.avg_total_synthesis_ms || summary.avg_synthesis_ms || 0;
  const activeSynthMs = summary.avg_active_synth_ms || initialSynthMs;
  const prerollMs = summary.avg_preroll_wait_ms || 0;
  const prepMs = summary.avg_play_prep_ms || 0;
  const sumMs = discordMs + queueMs + initialSynthMs + prerollMs + prepMs;

  const totalLbl = document.getElementById("lat-breakdown-total");
  if (totalLbl) {
    totalLbl.textContent = (summary.total_count > 0) ? `平均所要: ${sumMs.toFixed(1)} ms` : "合計: -- ms";
  }

  const barDiscord = document.getElementById("lat-bar-discord");
  const barQueue = document.getElementById("lat-bar-queue");
  const barSynth = document.getElementById("lat-bar-synth");
  const barPreroll = document.getElementById("lat-bar-preroll");
  const barPrep = document.getElementById("lat-bar-prep");

  if (sumMs > 0) {
    const dPct = ((discordMs / sumMs) * 100).toFixed(1);
    const qPct = ((queueMs / sumMs) * 100).toFixed(1);
    const sPct = ((initialSynthMs / sumMs) * 100).toFixed(1);
    const prePct = ((prerollMs / sumMs) * 100).toFixed(1);
    const pPct = ((prepMs / sumMs) * 100).toFixed(1);

    if (barDiscord) {
      barDiscord.style.width = `${(discordMs / sumMs) * 100}%`;
      barDiscord.title = `Discord通信: ${discordMs.toFixed(1)}ms (${dPct}%)`;
    }
    if (barQueue) {
      barQueue.style.width = `${(queueMs / sumMs) * 100}%`;
      barQueue.title = `キュー待機: ${queueMs.toFixed(1)}ms (${qPct}%)`;
    }
    if (barSynth) {
      barSynth.style.width = `${(initialSynthMs / sumMs) * 100}%`;
      barSynth.title = `初動TTS推論: ${initialSynthMs.toFixed(1)}ms (${sPct}%) (全文総推論: ${totalSynthMs.toFixed(1)}ms, 非キャッシュ実測: ${activeSynthMs.toFixed(1)}ms)`;
    }
    if (barPreroll) {
      barPreroll.style.width = `${(prerollMs / sumMs) * 100}%`;
      barPreroll.title = `Preroll待機 (バッファ蓄積): ${prerollMs.toFixed(1)}ms (${prePct}%)`;
    }
    if (barPrep) {
      barPrep.style.width = `${(prepMs / sumMs) * 100}%`;
      barPrep.title = `再生準備: ${prepMs.toFixed(1)}ms (${pPct}%)`;
    }
  } else {
    if (barDiscord) barDiscord.style.width = "0%";
    if (barQueue) barQueue.style.width = "0%";
    if (barSynth) barSynth.style.width = "0%";
    if (barPreroll) barPreroll.style.width = "0%";
    if (barPrep) barPrep.style.width = "0%";
  }

  const valDiscord = document.getElementById("lat-val-discord");
  if (valDiscord) valDiscord.textContent = (summary.total_count > 0) ? `${discordMs.toFixed(1)} ms` : "-- ms";
  const valQueue = document.getElementById("lat-val-queue");
  if (valQueue) valQueue.textContent = (summary.total_count > 0) ? `${queueMs.toFixed(1)} ms` : "-- ms";
  const valSynth = document.getElementById("lat-val-synth");
  if (valSynth) {
    if (summary.total_count > 0) {
      if (initialSynthMs < 5.0 && totalSynthMs > initialSynthMs) {
        valSynth.textContent = `${initialSynthMs.toFixed(1)} ms (総計 ${Math.round(totalSynthMs)}ms)`;
      } else {
        valSynth.textContent = `${initialSynthMs.toFixed(1)} ms`;
      }
      valSynth.title = `初動推論: ${initialSynthMs.toFixed(1)}ms / 全文総推論: ${totalSynthMs.toFixed(1)}ms / 非キャッシュ実測: ${activeSynthMs.toFixed(1)}ms`;
    } else {
      valSynth.textContent = "-- ms";
    }
  }
  const valPreroll = document.getElementById("lat-val-preroll");
  if (valPreroll) {
    valPreroll.textContent = (summary.total_count > 0) ? `${prerollMs.toFixed(1)} ms` : "-- ms";
    valPreroll.style.color = (prerollMs > 0) ? "#e67e22" : "#eee";
  }
  const valPrep = document.getElementById("lat-val-prep");
  if (valPrep) valPrep.textContent = (summary.total_count > 0) ? `${prepMs.toFixed(1)} ms` : "-- ms";

  // 4. ワーカー別 推論速度サマリー
  const workerContainer = document.getElementById("latency-worker-summary-cards");
  if (workerContainer) {
    const workerEntries = Object.entries(workerStats).filter(([, st]) => st && st.count > 0);
    if (workerEntries.length === 0) {
      workerContainer.innerHTML = '<div style="color:var(--text-dim);font-size:12px;padding:8px;">計測データ待機中...</div>';
    } else {
      const profNodes = (profiler && profiler.nodes) ? profiler.nodes : {};
      const strongestNodes = (profiler && profiler.strongest_nodes) ? profiler.strongest_nodes : {};
      const strongestMachines = (profiler && profiler.strongest_machines) ? profiler.strongest_machines : {};

      workerContainer.innerHTML = workerEntries.map(([lbl, stat]) => {
        const sw = formatSmartWorker(lbl, "");
        const isGpu = lbl.toUpperCase().includes("GPU") || /(RTX|GTX|RADEON|ARC|GEFORCE|TITAN|NV_|[0-9]{4})/i.test(sw.machine + " " + lbl);
        const isCache = lbl.includes("キャッシュ");
        const icon = isCache ? "⚡" : (isGpu ? "🎮" : "🏢");
        const color = isCache ? "#a8ff78" : (isGpu ? "#50e6ff" : "#f39c12");

        // プロファイラからノード統計を検索
        let nodeProf = null;
        for (const [key, p] of Object.entries(profNodes)) {
          if (
            (p.machine_name && sw.machine.includes(p.machine_name)) ||
            (p.machine_name && p.machine_name.includes(sw.machine)) ||
            key.includes(sw.machine) ||
            lbl.includes(p.node_id) ||
            (p.ip && lbl.includes(p.ip))
          ) {
            nodeProf = p;
            break;
          }
        }

        const engKey = sw.engine.toLowerCase();
        let isStrongest = false;
        if (nodeProf && nodeProf.is_strongest_gpu) {
          isStrongest = true;
        } else if (strongestMachines[engKey] && (sw.machine.includes(strongestMachines[engKey]) || strongestMachines[engKey].includes(sw.machine))) {
          isStrongest = true;
        } else if (strongestNodes[engKey] && (lbl.includes(strongestNodes[engKey]) || (nodeProf && nodeProf.node_id === strongestNodes[engKey]))) {
          isStrongest = true;
        } else if (isGpu && (sw.machine.includes("3090") || sw.machine.includes("4090") || sw.machine.includes("TITAN"))) {
          // 最低限のフォールバック (RTX 3090 / 4090 等のフラグシップGPUを認識)
          isStrongest = true;
        }

        // バッジ生成
        let tierBadge = '';
        if (isCache) {
          tierBadge = '<span class="badge" style="background:rgba(168,255,120,0.15);color:#a8ff78;font-size:9px;padding:1px 5px;border-radius:4px;">L1/L2 即答</span>';
        } else if (isStrongest) {
          tierBadge = '<span class="badge" style="background:rgba(255,215,0,0.2);color:#ffd700;font-size:9px;padding:1px 5px;border-radius:4px;border:1px solid rgba(255,215,0,0.4);">👑 最強GPU (長文担当)</span>';
        } else if (isGpu) {
          tierBadge = '<span class="badge" style="background:rgba(80,230,255,0.15);color:#50e6ff;font-size:9px;padding:1px 5px;border-radius:4px;">🎮 サブGPU (短文高速)</span>';
        } else {
          tierBadge = '<span class="badge" style="background:rgba(243,156,18,0.15);color:#f39c12;font-size:9px;padding:1px 5px;border-radius:4px;">🏢 CPUマシン</span>';
        }

        // ms/文字レート表示
        let speedRateHtml = '';
        if (nodeProf && nodeProf.sample_count > 0 && nodeProf.ms_per_char > 0) {
          speedRateHtml = `<div style="font-size:10px;color:#a8ff78;font-weight:600;margin-top:2px;">⚡ 約 ${nodeProf.ms_per_char.toFixed(1)} ms/字</div>`;
        } else {
          speedRateHtml = `<div style="font-size:9px;color:var(--text-dim);">推論速度</div>`;
        }

        return `
          <div style="background:rgba(0,0,0,0.25);padding:10px 12px;border-radius:6px;border:1px solid rgba(255,255,255,0.06);display:flex;align-items:center;gap:10px;${isStrongest ? 'border-left:3px solid #ffd700;' : ''}">
            <div style="font-size:20px;">${icon}</div>
            <div style="flex:1;min-width:0;">
              <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;margin-bottom:2px;">
                <span style="font-weight:600;font-size:12px;color:var(--text-normal);">${escapeHtml(sw.machine)}</span>
                <span style="font-size:10px;color:var(--text-dim);">/ ${escapeHtml(sw.engine)}</span>
                ${tierBadge}
              </div>
              <div style="font-size:10px;color:var(--text-dim);">
                ${stat.count}件処理 ${nodeProf && nodeProf.base_latency_ms ? `(基本遅延: ${Math.round(nodeProf.base_latency_ms)}ms)` : ''}
              </div>
            </div>
            <div style="text-align:right;">
              <div style="font-weight:700;font-size:14px;color:${color};">
                ${stat.avg_synthesis_ms} ms
              </div>
              ${speedRateHtml}
            </div>
          </div>
        `;
      }).join("");
    }
  }

  // 5. 直近履歴テーブル (アコーディオンガントチャート展開対応)
  const tbody = document.getElementById("latency-history-tbody");
  if (tbody) {
    if (history.length === 0) {
      tbody.innerHTML = `<tr><td colspan="9" style="padding:14px;text-align:center;color:var(--text-dim);">まだ発話再生履歴がありません。VCで発言するとここに実測ラグが表示されます。</td></tr>`;
    } else {
      tbody.innerHTML = history.slice(0, 15).map((item, idx) => {
        const turnTtfs = item.turn_ttfs_ms !== undefined ? item.turn_ttfs_ms : (item.ttfs_ms !== undefined ? item.ttfs_ms : item.total_latency_ms);
        const queueWait = item.queue_wait_ms || 0;
        const underrunMs = item.underrun_ms || 0;

        // 状態バッジ判定
        let statusBadge = '';
        if (underrunMs > 0) {
          statusBadge = `<span class="badge" style="background:#ed4245;color:white;font-size:9px;padding:2px 6px;font-weight:600;">🔴 音飛び (${underrunMs}ms)</span>`;
        } else if (item.is_cached) {
          statusBadge = '<span class="badge" style="background:#23a55a;color:white;font-size:9px;padding:2px 6px;font-weight:600;">⚡ キャッシュ</span>';
        } else if (item.is_fallback) {
          statusBadge = '<span class="badge" style="background:#f39c12;color:white;font-size:9px;padding:2px 6px;font-weight:600;">🛡️ 退避</span>';
        } else if (turnTtfs < 250) {
          statusBadge = '<span class="badge" style="background:#00b0f4;color:white;font-size:9px;padding:2px 6px;font-weight:600;">⚡ 神速即応</span>';
        } else if (turnTtfs < 600) {
          statusBadge = '<span class="badge" style="background:#5865f2;color:white;font-size:9px;padding:2px 6px;font-weight:600;">🟢 シームレス</span>';
        } else {
          statusBadge = '<span class="badge" style="background:#747f8d;color:white;font-size:9px;padding:2px 6px;">通常</span>';
        }

        // 初動ラグ (TTFS) セル - Core/Preroll分解表示
        const ttfsColor = turnTtfs < 250 ? "#50e6ff" : (turnTtfs < 600 ? "#a8ff78" : (turnTtfs < 1500 ? "#f39c12" : "#ed4245"));
        const queueWaitHtml = queueWait > 50 ? `<div style="font-size:9px;color:var(--text-dim);font-weight:normal;">(+${Math.round(queueWait)}ms待機)</div>` : '';
        const coreTtfs = item.core_ttfs_ms !== undefined ? item.core_ttfs_ms : (item.turn_ttfs_ms !== undefined ? Math.max(0, item.turn_ttfs_ms - (item.preroll_wait_ms || 0)) : 0);
        const prerollWait = item.preroll_wait_ms !== undefined ? item.preroll_wait_ms : 0;
        const maskingRatio = item.masking_ratio !== undefined ? item.masking_ratio : 0;
        let ttfsBreakdown = '';
        if (coreTtfs > 0 || prerollWait > 0) {
          ttfsBreakdown = `
            <div style="font-size:9px;font-weight:normal;display:flex;gap:3px;justify-content:flex-end;align-items:center;margin-top:2px;">
              <span style="background:rgba(80,230,255,0.15);color:#50e6ff;padding:0 3px;border-radius:2px;" title="推論起因ラグ (Core)">${Math.round(coreTtfs)}</span>
              <span style="color:var(--text-dim);font-size:8px;">+</span>
              <span style="background:rgba(230,126,34,0.15);color:#e67e22;padding:0 3px;border-radius:2px;" title="Preroll待機時間">${Math.round(prerollWait)}</span>
            </div>
          `;
        }
        let maskingHtml = '';
        if (maskingRatio > 0 && !item.is_cached && item.chunks && item.chunks.length > 1) {
          const mColor = maskingRatio >= 100 ? '#2ecc71' : (maskingRatio >= 80 ? '#a8ff78' : (maskingRatio >= 50 ? '#f1c40f' : '#ed4245'));
          maskingHtml = `<div style="font-size:9px;font-weight:600;color:${mColor};margin-top:2px;" title="推論隠蔽率: 再生中に裏で完了した推論の割合">${maskingRatio}% 隠蔽</div>`;
        }
        const ttfsCell = `
          <div style="text-align:right;white-space:nowrap;">
            <span style="font-weight:700;color:${ttfsColor};font-size:12px;">${turnTtfs} ms</span>
            ${ttfsBreakdown}
            ${queueWaitHtml}
            ${maskingHtml}
          </div>
        `;

        // スマートワーカーバッジ (マシン + エンジン)
        const sw = formatSmartWorker(item.worker_machine ? `${item.worker_machine} / ${item.worker_engine}` : item.worker_label, item.provider);
        const mBadgeBg = sw.machine.includes("2022") ? "#5865f2" : (sw.machine.includes("2017") ? "#9b59b6" : "#3ba55c");
        const workerBadges = `
          <div style="display:inline-flex;gap:4px;align-items:center;flex-wrap:nowrap;">
            <span class="badge" style="background:${mBadgeBg};color:white;font-size:10px;padding:2px 6px;border-radius:4px;font-weight:600;white-space:nowrap;">${escapeHtml(sw.machine)}</span>
            <span class="badge" style="background:rgba(255,255,255,0.08);color:#eee;font-size:10px;padding:2px 5px;border-radius:4px;white-space:nowrap;">${escapeHtml(sw.engine)}</span>
          </div>
        `;

        // 倍速 (RTF)
        const rtfVal = item.rtf || 0;
        const rtfSpeed = rtfVal > 0 ? (1 / rtfVal).toFixed(1) : 0;
        const rtfColor = rtfVal > 0 && rtfVal < 0.4 ? "#50e6ff" : (rtfVal < 1.0 ? "#a8ff78" : "#f39c12");
        const rtfCell = rtfVal > 0
          ? `<div style="text-align:right;font-family:monospace;white-space:nowrap;"><span style="color:${rtfColor};font-weight:700;">${rtfVal.toFixed(2)}x</span><div style="font-size:9px;color:var(--text-dim);">${rtfSpeed}倍速</div></div>`
          : `<div style="text-align:right;color:var(--text-dim);">--</div>`;

        // 余裕度 (Headroom 4段階インテリジェント表示)
        const hrVal = item.buffer_headroom_ms !== undefined ? item.buffer_headroom_ms : 0;
        let hrColor = "#a8ff78";
        let hrText = "";
        if (hrVal < 0) {
          hrColor = "#ed4245";
          hrText = `${hrVal}ms 🔴 途切れ`;
        } else if (hrVal < 200) {
          hrColor = "#f1c40f";
          hrText = `+${hrVal}ms ⚡ 僅少`;
        } else if (hrVal < 800) {
          hrColor = "#a8ff78";
          hrText = `+${hrVal}ms 🟢 安全`;
        } else {
          hrColor = "#50e6ff";
          hrText = `+${hrVal}ms 🛡️ 潤沢`;
        }

        const hasChunks = item.chunks && item.chunks.length > 0;
        const toggleIcon = hasChunks ? `<span style="cursor:pointer;color:#50e6ff;font-size:12px;" onclick="toggleLatencyDetail(${idx})">▶</span>` : '';

        let rowHtml = `
          <tr id="lat-row-${idx}" style="border-bottom:1px solid rgba(255,255,255,0.04);cursor:${hasChunks ? 'pointer' : 'default'};" ${hasChunks ? `onclick="toggleLatencyDetail(${idx})"` : ''}>
            <td style="padding:6px 8px;text-align:center;">${toggleIcon}</td>
            <td style="padding:6px 8px;color:var(--text-dim);font-family:monospace;white-space:nowrap;">${escapeHtml(item.timestamp)}</td>
            <td style="padding:6px 8px;max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">
              <strong style="color:var(--text-normal);">${escapeHtml(item.user_name)}:</strong>
              <span style="color:var(--text-muted);">${escapeHtml(item.text_preview)}</span>
            </td>
            <td style="padding:6px 8px;color:var(--text-normal);white-space:nowrap;">${escapeHtml(item.speaker_name)}</td>
            <td style="padding:6px 8px;white-space:nowrap;">${workerBadges}</td>
            <td style="padding:6px 8px;">${ttfsCell}</td>
            <td style="padding:6px 8px;">${rtfCell}</td>
            <td style="padding:6px 8px;text-align:right;font-weight:600;color:${hrColor};white-space:nowrap;font-family:monospace;">${hrText}</td>
            <td style="padding:6px 8px;text-align:center;white-space:nowrap;">${statusBadge}</td>
          </tr>
        `;

        if (hasChunks) {
          const splitBadge = (item.split_ms !== undefined && item.split_ms > 0)
            ? `<span class="badge" style="background:rgba(255,255,255,0.08);color:#50e6ff;font-size:10px;padding:2px 6px;border-radius:4px;">⏱️ 形態素解析: ${item.split_ms}ms</span>`
            : '';
          let maskingBadge = '';
          if (item.is_cached) {
            maskingBadge = `<span class="badge" style="background:rgba(80,230,255,0.15);color:#50e6ff;font-size:10px;padding:2px 6px;border-radius:4px;font-weight:600;">⚡ キャッシュ即時再生</span>`;
          } else if (maskingRatio > 0 && item.chunks && item.chunks.length > 1) {
            const mBg = maskingRatio >= 100 ? 'rgba(46,204,113,0.15)' : (maskingRatio >= 50 ? 'rgba(241,196,15,0.15)' : 'rgba(237,66,69,0.15)');
            const mClr = maskingRatio >= 100 ? '#2ecc71' : (maskingRatio >= 50 ? '#f1c40f' : '#ed4245');
            maskingBadge = `<span class="badge" style="background:${mBg};color:${mClr};border:1px solid ${mClr}40;font-size:10px;padding:2px 6px;border-radius:4px;font-weight:600;">🛡️ 推論隠蔽率: ${maskingRatio}% ${maskingRatio >= 100 ? '(全パーツ先行完了)' : '(一部並行)'}</span>`;
          }
          const maxDur = Math.max(...item.chunks.map(c => (c.duration_ms || 1000)), 2000);

          rowHtml += `
            <tr id="lat-detail-${idx}" style="display:none;background:rgba(0,0,0,0.35);border-bottom:1px solid rgba(255,255,255,0.08);">
              <td colspan="9" style="padding:10px 16px 14px 28px;">
                <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;flex-wrap:wrap;gap:6px;">
                  <div style="font-size:11px;font-weight:600;color:#50e6ff;display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                    <span>🧩 パーツ別先行ストリーミング タイムライン内訳:</span>
                    ${splitBadge}
                    ${maskingBadge}
                  </div>
                  <div style="font-size:10px;color:var(--text-dim);">推論時間 (水色) vs 再生時間 (黄枠)</div>
                </div>
                <div style="display:flex;flex-direction:column;gap:6px;">
                  ${item.chunks.map((ch, cIdx) => {
                    const cRole = ch.role === 'name' ? '【名前先行】' : `【文 ${cIdx}】`;
                    const cMargin = ch.buffer_remaining_ms !== undefined ? ch.buffer_remaining_ms : (ch.buffer_headroom_ms !== undefined ? ch.buffer_headroom_ms : null);
                    let cMColor = 'var(--text-dim)';
                    let cMText = '--';
                    if (cMargin !== null) {
                      if (cMargin < 0) {
                        cMColor = '#ed4245';
                        cMText = `${Math.round(cMargin)}ms 途切れ (アンダーラン)`;
                      } else if (cMargin < 200) {
                        cMColor = '#f1c40f';
                        cMText = `+${Math.round(cMargin)}ms 余裕 (僅少)`;
                      } else if (cIdx === 0 && ch.role === 'name') {
                        cMColor = '#50e6ff';
                        cMText = `+${Math.round(cMargin)}ms (名前先行バッファ)`;
                      } else if (cIdx === 1 && prerollWait > 0) {
                        cMColor = '#a8ff78';
                        cMText = `+${Math.round(cMargin)}ms 余裕 (Preroll確保)`;
                      } else {
                        cMColor = '#a8ff78';
                        cMText = `+${Math.round(cMargin)}ms 余裕 (先行合成)`;
                      }
                    }
                    const sMs = ch.synthesis_ms || ch.synth_ms || 0;
                    const dMs = ch.duration_ms || 1000;
                    const cRtf = dMs > 0 ? (sMs / dMs).toFixed(2) : 0;
                    const synthWidthPct = Math.min(100, Math.max(5, (sMs / maxDur) * 100));
                    const playWidthPct = Math.min(100, Math.max(10, (dMs / maxDur) * 100));
                    const swChunk = formatSmartWorker(ch.worker_label || ch.worker, ch.provider);

                    return `
                      <div style="background:rgba(255,255,255,0.02);border:1px solid rgba(255,255,255,0.05);border-radius:6px;padding:6px 10px;">
                        <div style="display:flex;align-items:center;gap:8px;font-size:11px;margin-bottom:4px;flex-wrap:wrap;">
                          <strong style="color:var(--text-normal);min-width:65px;">${cRole}</strong>
                          <span style="color:var(--text-muted);flex:1;min-width:120px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">「${escapeHtml(ch.text)}」</span>
                          <span class="badge" style="background:rgba(255,255,255,0.08);color:#ddd;font-size:9px;padding:1px 5px;">${escapeHtml(swChunk.machine)}</span>
                          <span style="color:#50e6ff;font-family:monospace;font-size:10px;">推論: ${sMs}ms</span>
                          <span style="color:#f1c40f;font-family:monospace;font-size:10px;">再生: ${dMs}ms</span>
                          <span style="color:#a8ff78;font-family:monospace;font-size:10px;font-weight:600;">(RTF: ${cRtf}x)</span>
                          <span style="color:${cMColor};font-weight:700;font-family:monospace;font-size:10px;">${cMText}</span>
                        </div>
                        <div style="height:6px;background:rgba(255,255,255,0.06);border-radius:3px;display:flex;overflow:hidden;position:relative;">
                          <div style="width:${synthWidthPct}%;background:#50e6ff;height:100%;border-radius:3px;" title="推論時間: ${sMs}ms"></div>
                          <div style="position:absolute;left:0;top:0;width:${playWidthPct}%;height:100%;border:1px dashed #f1c40f;pointer-events:none;" title="再生時間枠: ${dMs}ms"></div>
                        </div>
                      </div>
                    `;
                  }).join('')}
                </div>
              </td>
            </tr>
          `;
        }

        return rowHtml;
      }).join("");
    }
  }

  // 5. 直近15件の初動ラグ推移ミニグラフ (Sparkline) の描画
  renderLatencySparkline(history, summary);
}

// 直近15件の初動ラグ推移ミニグラフ (Sparkline SVG)
function renderLatencySparkline(history, summary) {
  const container = document.getElementById("latency-sparkline-container");
  if (!container) return;

  const sessionBadge = document.getElementById("latency-session-badge");
  if (sessionBadge && summary) {
    const sId = summary.session_id || 1;
    const sCnt = summary.session_record_count !== undefined ? summary.session_record_count : (history ? history.length : 0);
    const idleMin = summary.idle_seconds_ago ? Math.round(summary.idle_seconds_ago / 60) : 0;
    const idleInfo = idleMin > 0 ? ` (前回発話: ${idleMin}分前)` : '';
    sessionBadge.textContent = `セッション #${sId} (${sCnt}件)${idleInfo}`;
  }

  if (!history || history.length === 0) {
    container.innerHTML = '<span style="color:var(--text-dim);font-size:11px;">計測データ待機中...</span>';
    return;
  }

  // 最新15件を時系列（古い方から新しい方へ）に並べ替え
  const items = history.slice(0, 15).reverse();
  const n = items.length;
  if (n < 1) {
    container.innerHTML = '<span style="color:var(--text-dim);font-size:11px;">計測データ待機中...</span>';
    return;
  }

  const svgW = 600;
  const svgH = 95;
  const padL = 38;
  const padR = 25;
  const padT = 16;
  const padB = 22;
  const plotW = svgW - padL - padR;
  const plotH = svgH - padT - padB;

  const ttfses = items.map(h => (h.turn_ttfs_ms !== undefined ? h.turn_ttfs_ms : (h.ttfs_ms || h.total_latency_ms || 0)));
  const maxVal = Math.max(700, Math.max(...ttfses) * 1.15);

  const getY = val => Math.round(padT + plotH - (Math.min(val, maxVal) / maxVal) * plotH);
  const getX = idx => Math.round(padL + (n === 1 ? plotW / 2 : (idx / (n - 1)) * plotW));

  const y250 = getY(250);
  const y600 = getY(600);

  const points = items.map((h, i) => `${getX(i)},${getY(ttfses[i])}`).join(" ");

  let svg = `<svg viewBox="0 0 ${svgW} ${svgH}" style="width:100%;height:100%;display:block;" preserveAspectRatio="none">`;

  // 目標ライン 250ms (緑破線)
  svg += `<line x1="${padL}" y1="${y250}" x2="${svgW - padR}" y2="${y250}" stroke="#2ecc71" stroke-width="1" stroke-dasharray="4,3" opacity="0.6"/>`;
  svg += `<text x="${padL - 4}" y="${y250 + 3}" fill="#2ecc71" font-size="9" text-anchor="end" opacity="0.8">250ms</text>`;

  // 許容ライン 600ms (オレンジ破線)
  if (maxVal > 500) {
    svg += `<line x1="${padL}" y1="${y600}" x2="${svgW - padR}" y2="${y600}" stroke="#f39c12" stroke-width="1" stroke-dasharray="4,3" opacity="0.4"/>`;
    svg += `<text x="${padL - 4}" y="${y600 + 3}" fill="#f39c12" font-size="9" text-anchor="end" opacity="0.7">600ms</text>`;
  }

  // 折れ線
  if (n > 1) {
    svg += `<polyline points="${points}" fill="none" stroke="#5865f2" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>`;
  }

  // データ点 (サークル)
  items.forEach((h, i) => {
    const x = getX(i);
    const y = getY(ttfses[i]);
    const val = ttfses[i];
    const isCached = h.is_cached;
    const ptColor = isCached ? "#50e6ff" : (val < 250 ? "#a8ff78" : (val < 600 ? "#5865f2" : "#ed4245"));
    const origIdx = history.indexOf(h);
    const cVal = h.core_ttfs_ms !== undefined ? h.core_ttfs_ms : (h.turn_ttfs_ms !== undefined ? Math.max(0, h.turn_ttfs_ms - (h.preroll_wait_ms || 0)) : 0);
    const pVal = h.preroll_wait_ms || 0;
    const tip = `[${h.timestamp || ''}] ${escapeHtml(h.speaker_name || '')}: ${val}ms (Core: ${Math.round(cVal)}ms + Pre: ${Math.round(pVal)}ms) | ${isCached ? 'キャッシュ' : (h.worker_label || '推論')}`;

    svg += `<g style="cursor:pointer;" onclick="highlightLatencyRow(${origIdx})">
      <circle cx="${x}" cy="${y}" r="4.5" fill="${ptColor}" stroke="#1e1f22" stroke-width="1.5">
        <title>${tip}</title>
      </circle>
      <text x="${x}" y="${svgH - 6}" fill="var(--text-dim, #72767d)" font-size="8" text-anchor="middle">${escapeHtml(h.timestamp ? h.timestamp.slice(3) : '')}</text>
    </g>`;
  });

  svg += `</svg>`;
  container.innerHTML = svg;
}

// グラフの点をクリックしたときにテーブル行をハイライト
window.highlightLatencyRow = function(idx) {
  const row = document.getElementById(`lat-row-${idx}`);
  if (row) {
    row.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    row.style.transition = 'background 0.2s';
    row.style.background = 'rgba(88,101,242,0.3)';
    setTimeout(() => {
      row.style.background = '';
    }, 1200);
  }
};

// レイテンシ集計手動リセット
window.resetLatencyMetrics = async function() {
  if (!confirm("レイテンシ集計をリセットしますか？\n（長時間のアイドル後に前回の数値を引きずらず、新しいセッションとして計測を開始できます）")) {
    return;
  }
  try {
    const res = await fetch(`/api/system/latency/reset?guild_id=${currentGuildId}`, {
      method: "POST"
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    showToast(data.message || "レイテンシ集計をリセットしました。", "success");
    if (typeof fetchSystemMetrics === 'function') {
      fetchSystemMetrics();
    }
  } catch (err) {
    showToast(`リセット失敗: ${err.message}`, "error");
  }
};

// 履歴行の展開トグル関数
window.toggleLatencyDetail = function(idx) {
  const detailRow = document.getElementById(`lat-detail-${idx}`);
  const row = document.getElementById(`lat-row-${idx}`);
  if (!detailRow) return;
  if (detailRow.style.display === "none") {
    detailRow.style.display = "table-row";
    if (row) {
      const icon = row.querySelector("td span");
      if (icon) icon.textContent = "▼";
    }
  } else {
    detailRow.style.display = "none";
    if (row) {
      const icon = row.querySelector("td span");
      if (icon) icon.textContent = "▶";
    }
  }
};

function renderHostBotCpuChart(history) {
  renderLineChart("host-bot-cpu-chart", history, {
    yMin: 0,
    yMax: 100,
    yFormat: (val) => `${Math.round(val)}%`,
    thresholds: [
      { value: 70, color: "rgba(250, 166, 26, 0.7)", label: "70% 並列上限" },
      { value: 85, color: "rgba(237, 66, 69, 0.7)", label: "85% 退避" }
    ],
    series: HOST_BOT_CPU_SERIES,
    getValue: (pt, key) => {
      if (key === "host" && pt.host) return (typeof pt.host.cpu_percent === "number") ? pt.host.cpu_percent : pt.host.cpu;
      if (key === "bot" && pt.bot) return (typeof pt.bot.cpu_percent === "number") ? pt.bot.cpu_percent : pt.bot.cpu;
      return null;
    }
  });
}

function renderHostBotMemoryChart(history) {
  // 履歴全体の最大ホストメモリ(GB)を算出
  let maxGb = 16;
  if (history && history.length > 0) {
    history.forEach(pt => {
      if (pt.host && typeof pt.host.mem_total_gb === "number" && pt.host.mem_total_gb > maxGb) {
        maxGb = pt.host.mem_total_gb;
      }
      if (pt.host && typeof pt.host.mem_used_gb === "number" && pt.host.mem_used_gb * 1.2 > maxGb) {
        maxGb = pt.host.mem_used_gb * 1.2;
      }
    });
  }
  maxGb = Math.ceil(maxGb);

  renderLineChart("host-bot-mem-chart", history, {
    yMin: 0,
    yMax: maxGb,
    yFormat: (gb) => `${gb.toFixed(1)}GB`,
    thresholds: [],
    series: HOST_BOT_MEM_SERIES,
    getValue: (pt, key) => {
      if (key === "host" && pt.host) {
        if (typeof pt.host.mem_used_gb === "number") return pt.host.mem_used_gb;
        if (typeof pt.host.mem_used_mb === "number") return pt.host.mem_used_mb / 1024;
      }
      if (key === "bot" && pt.bot) {
        if (typeof pt.bot.mem_mb === "number") return pt.bot.mem_mb / 1024;
        if (typeof pt.bot.memory_mb === "number") return pt.bot.memory_mb / 1024;
      }
      return null;
    }
  });
}

// 互換性維持ラッパー
function renderCpuChart(history) { renderHostBotCpuChart(history); }
function renderMemoryChart(history) { renderHostBotMemoryChart(history); }

function renderWorkerCpuChart(history) {
  renderLineChart("metrics-cpu-chart", history, {
    yMin: 0,
    yMax: 100,
    yFormat: (val) => `${Math.round(val)}%`,
    thresholds: [
      { value: 70, color: "rgba(250, 166, 26, 0.7)", label: "70% 警告" },
      { value: 85, color: "rgba(237, 66, 69, 0.7)", label: "85% 高負荷" }
    ],
    series: WORKER_CPU_SERIES,
    getValue: (pt, key) => (pt && typeof pt[key] === "number") ? pt[key] : null
  });
}

function renderWorkerMemoryChart(history) {
  let maxGb = 16;
  if (history && history.length > 0) {
    history.forEach(pt => {
      if (typeof pt.mem_total_gb === "number" && pt.mem_total_gb > maxGb) maxGb = pt.mem_total_gb;
      if (typeof pt.gpu_mem_total_gb === "number" && pt.gpu_mem_total_gb > maxGb) maxGb = pt.gpu_mem_total_gb;
      if (typeof pt.mem_used_gb === "number" && pt.mem_used_gb * 1.2 > maxGb) maxGb = pt.mem_used_gb * 1.2;
    });
  }
  maxGb = Math.ceil(maxGb);

  renderLineChart("metrics-mem-chart", history, {
    yMin: 0,
    yMax: maxGb,
    yFormat: (gb) => `${gb.toFixed(1)}GB`,
    thresholds: [],
    series: WORKER_MEM_SERIES,
    getValue: (pt, key) => (pt && typeof pt[key] === "number") ? pt[key] : null
  });
}

function renderLineChart(canvasId, history, options) {
  const canvas = document.getElementById(canvasId);
  if (!canvas || typeof canvas.getContext !== "function") return;

  const rect = canvas.getBoundingClientRect();
  const parentW = canvas.parentElement ? canvas.parentElement.clientWidth : 0;
  const parentH = canvas.parentElement ? canvas.parentElement.clientHeight : 0;
  // 非表示タブ内などでサイズが0の場合は描画をスキップ
  if (rect.width === 0 && rect.height === 0 && parentW === 0 && parentH === 0) return;

  const ctx = canvas.getContext("2d");
  if (!ctx) return;

  const dpr = window.devicePixelRatio || 1;
  const width = (rect.width > 30) ? rect.width : (parentW > 30 ? parentW : 360);
  const height = (rect.height > 30) ? rect.height : (parentH > 30 ? parentH : 180);

  canvas.width = width * dpr;
  canvas.height = height * dpr;

  ctx.save();
  ctx.scale(dpr, dpr);

  // 余白設定
  const padLeft = 45;
  const padRight = 20;
  const padTop = 15;
  const padBottom = 25;
  const plotWidth = width - padLeft - padRight;
  const plotHeight = height - padTop - padBottom;

  ctx.clearRect(0, 0, width, height);

  if (!history || history.length === 0) {
    ctx.fillStyle = "#72767d";
    ctx.font = "12px sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("メトリクス収集中... (30秒間隔)", width / 2, height / 2);
    ctx.restore();
    return;
  }

  const { yMin, yMax, yFormat, thresholds, getValue } = options;
  const yRange = yMax - yMin || 1;

  // 1. 水平グリッド線 & Y軸目盛り (4分割)
  const gridSteps = 4;
  ctx.lineWidth = 1;
  ctx.strokeStyle = "rgba(255, 255, 255, 0.07)";
  ctx.fillStyle = "#72767d";
  ctx.font = "10px sans-serif";
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";

  for (let i = 0; i <= gridSteps; i++) {
    const ratio = i / gridSteps;
    const yVal = yMin + ratio * yRange;
    const y = padTop + plotHeight - ratio * plotHeight;

    ctx.beginPath();
    ctx.setLineDash([]);
    ctx.moveTo(padLeft, y);
    ctx.lineTo(padLeft + plotWidth, y);
    ctx.stroke();

    ctx.fillText(yFormat(yVal), padLeft - 6, y);
  }

  // 2. 閾値ガイドライン (CPUチャート等)
  if (thresholds && thresholds.length > 0) {
    thresholds.forEach(th => {
      if (th.value >= yMin && th.value <= yMax) {
        const ratio = (th.value - yMin) / yRange;
        const y = padTop + plotHeight - ratio * plotHeight;

        ctx.beginPath();
        ctx.setLineDash([3, 3]);
        ctx.strokeStyle = th.color;
        ctx.moveTo(padLeft, y);
        ctx.lineTo(padLeft + plotWidth, y);
        ctx.stroke();

        ctx.fillStyle = th.color;
        ctx.textAlign = "right";
        ctx.fillText(th.label, padLeft + plotWidth - 4, y - 6);
      }
    });
  }

  // 3. X軸時間目盛り (最初・中間・最後)
  ctx.setLineDash([]);
  ctx.fillStyle = "#72767d";
  ctx.font = "10px sans-serif";
  ctx.textAlign = "center";
  ctx.textBaseline = "top";

  const numPoints = history.length;
  const labelIndices = [];
  if (numPoints <= 3) {
    for (let i = 0; i < numPoints; i++) labelIndices.push(i);
  } else {
    labelIndices.push(0);
    if (numPoints > 6) labelIndices.push(Math.floor(numPoints / 2));
    labelIndices.push(numPoints - 1);
  }

  labelIndices.forEach(idx => {
    const pt = history[idx];
    if (!pt || !pt.time) return;
    const x = numPoints === 1
      ? padLeft + plotWidth / 2
      : padLeft + (idx / (numPoints - 1)) * plotWidth;
    ctx.fillText(pt.time, x, padTop + plotHeight + 6);
  });

  // 4. 各系列の折れ線描画
  const activeSeries = options.series || METRICS_SERIES;
  activeSeries.forEach(series => {
    let started = false;
    let lastX = null;
    let lastY = null;

    ctx.beginPath();
    if (series.dashed) {
      ctx.setLineDash([4, 4]);
    } else {
      ctx.setLineDash([]);
    }
    ctx.strokeStyle = series.color;
    ctx.lineWidth = series.width || 2;

    for (let i = 0; i < numPoints; i++) {
      const val = getValue(history[i], series.key);
      if (typeof val !== "number") continue;

      const x = numPoints === 1
        ? padLeft + plotWidth / 2
        : padLeft + (i / (numPoints - 1)) * plotWidth;
      const ratio = Math.max(0, Math.min(1, (val - yMin) / yRange));
      const y = padTop + plotHeight - ratio * plotHeight;

      if (!started) {
        ctx.moveTo(x, y);
        started = true;
      } else {
        ctx.lineTo(x, y);
      }
      lastX = x;
      lastY = y;
    }

    if (started) {
      ctx.stroke();

      // 最新点に小さなサークルマーカーを描画
      if (lastX !== null && lastY !== null) {
        ctx.beginPath();
        ctx.setLineDash([]);
        ctx.fillStyle = series.color;
        ctx.arc(lastX, lastY, 3, 0, Math.PI * 2);
        ctx.fill();
      }
    }
  });

  ctx.restore();
}

window.addEventListener("resize", () => {
  if (latestMetricsData) {
    renderSystemMetricsUI(latestMetricsData);
  }
});

async function purgeCache(target = 'all') {
  let confirmMsg = "全ての音声キャッシュ（Cloud & VOICEVOX）を削除しますか？\n（次回の読み上げ時に自動再生成されます）";
  if (target === 'cloud') {
    confirmMsg = "クラウドTTS（Azure / Google）のキャッシュを削除しますか？";
  } else if (target === 'voicevox') {
    confirmMsg = "VOICEVOX専用キャッシュ（20GB）を削除しますか？";
  }
  if (!confirm(confirmMsg)) return;

  try {
    const res = await fetch(`/api/cache/purge?guild_id=${currentGuildId}&target=${target}`, { method: "POST" });
    const data = await res.json();
    if (res.ok) {
      showToast(`キャッシュ (${data.target || target}) ${data.purged_files} 件をパージしました！`, "success");
      loadStats(currentGuildId);
    } else {
      showToast(data.error || "パージに失敗しました", "error");
    }
  } catch (e) {
    showToast("通信エラーが発生しました", "error");
  }
}

// --- キャッシュファイルエクスプローラー ---
let currentCeTarget = 'cloud';
let currentCePage = 1;
let currentCeSearch = '';
let ceSearchTimeout = null;
let currentPlayingAudio = null;
let currentPlayingBtn = null;

function switchCacheExplorerTarget(target) {
  currentCeTarget = target;
  currentCePage = 1;
  const cloudBtn = document.getElementById("ce-tab-cloud");
  const localBtn = document.getElementById("ce-tab-local");
  if (cloudBtn && localBtn) {
    if (target === 'cloud') {
      cloudBtn.className = "btn btn-sm btn-primary";
      localBtn.className = "btn btn-sm btn-secondary";
    } else {
      cloudBtn.className = "btn btn-sm btn-secondary";
      localBtn.className = "btn btn-sm btn-primary";
    }
  }
  loadCacheExplorerFiles();
}

function onCacheExplorerSearch() {
  if (ceSearchTimeout) clearTimeout(ceSearchTimeout);
  ceSearchTimeout = setTimeout(() => {
    const input = document.getElementById("ce-search-input");
    currentCeSearch = input ? input.value.trim() : "";
    currentCePage = 1;
    loadCacheExplorerFiles();
  }, 300);
}

function prevCacheExplorerPage() {
  if (currentCePage > 1) {
    currentCePage--;
    loadCacheExplorerFiles();
  }
}

function nextCacheExplorerPage() {
  currentCePage++;
  loadCacheExplorerFiles();
}

let ceSelectedFiles = new Set();

async function loadCacheExplorerFiles() {
  const tbody = document.getElementById("ce-file-list-tbody");
  const countBadge = document.getElementById("ce-count-badge");
  const pageIndicator = document.getElementById("ce-page-indicator");
  const paginationInfo = document.getElementById("ce-pagination-info");
  const prevBtn = document.getElementById("ce-prev-btn");
  const nextBtn = document.getElementById("ce-next-btn");
  const sortSelect = document.getElementById("ce-sort-select");
  const selectAllCb = document.getElementById("ce-select-all");

  // 選択状態のリセット
  ceSelectedFiles.clear();
  if (selectAllCb) selectAllCb.checked = false;
  updateCeBatchDeleteBtn();

  let sortBy = "mtime";
  let sortOrder = "desc";
  if (sortSelect && sortSelect.value) {
    const parts = sortSelect.value.split("_");
    sortBy = parts[0];
    sortOrder = parts[1] || "desc";
  }

  if (tbody) {
    tbody.innerHTML = `<tr><td colspan="9" style="text-align:center;padding:24px;color:var(--text-muted);">読み込み中... ⏳</td></tr>`;
  }

  try {
    const query = new URLSearchParams({
      guild_id: currentGuildId,
      target: currentCeTarget,
      page: currentCePage,
      per_page: 25,
      search: currentCeSearch,
      sort_by: sortBy,
      sort_order: sortOrder
    });
    const res = await fetch(`/api/cache/files?${query}`);
    if (res.status === 403) {
      if (tbody) tbody.innerHTML = `<tr><td colspan="9" style="text-align:center;padding:24px;color:#ed4245;">閲覧権限がありません</td></tr>`;
      return;
    }
    const data = await res.json();
    const files = data.files || [];
    const total = data.total || 0;
    const totalPages = data.total_pages || 1;
    currentCePage = data.page || 1;

    if (countBadge) countBadge.textContent = `${total}件`;
    if (pageIndicator) pageIndicator.textContent = `${currentCePage} / ${totalPages}`;
    if (prevBtn) prevBtn.disabled = (currentCePage <= 1);
    if (nextBtn) nextBtn.disabled = (currentCePage >= totalPages);

    const startIdx = total === 0 ? 0 : (currentCePage - 1) * (data.per_page || 25) + 1;
    const endIdx = Math.min(startIdx + files.length - 1, total);
    if (paginationInfo) paginationInfo.textContent = `${startIdx} - ${endIdx} / 全 ${total} 件`;

    if (!tbody) return;
    if (files.length === 0) {
      tbody.innerHTML = `<tr><td colspan="9" style="text-align:center;padding:24px;color:var(--text-muted);">該当するキャッシュファイルはありません</td></tr>`;
      return;
    }

    tbody.innerHTML = "";
    files.forEach(f => {
      const tr = document.createElement("tr");
      tr.style.borderBottom = "1px solid rgba(255,255,255,0.05)";

      const isChunk = !!f.is_chunk;
      const typeBadge = isChunk
        ? `<span class="badge" style="background:#f0b232;color:#111;font-size:10px;font-weight:600;padding:2px 6px;">パーツ</span>`
        : `<span class="badge" style="background:#5865f2;color:white;font-size:10px;font-weight:600;padding:2px 6px;">全文</span>`;

      const hitBadge = (f.hit_count > 1)
        ? `<span class="badge" style="background:#23a55a;color:white;font-size:11px;padding:2px 6px;">${f.hit_count}回 🔥</span>`
        : `<span style="color:var(--text-dim);font-size:11px;">1回</span>`;

      const displayText = f.text
        ? escapeHtml(f.text)
        : `<span style="color:var(--text-dim);font-style:italic;">${escapeHtml(f.filename)}</span>`;

      const speakerDisplay = f.speaker_name && f.speaker_name !== "-"
        ? `<div style="font-weight:600;color:var(--text-normal);">${escapeHtml(f.speaker_name)}</div><div style="font-size:10px;color:var(--text-dim);">${escapeHtml(f.provider || '')}</div>`
        : `<span style="color:var(--text-dim);font-size:11px;">${escapeHtml(f.provider || '-')}</span>`;

      tr.innerHTML = `
        <td style="padding:8px 10px;text-align:center;">
          <input type="checkbox" class="ce-file-cb" value="${escapeHtml(f.filename)}" onchange="onCacheFileSelectChange('${escapeHtml(f.filename)}', this.checked)" style="cursor:pointer;">
        </td>
        <td style="padding:8px 10px;text-align:center;">
          <button type="button" class="btn btn-secondary btn-sm play-btn" style="padding:3px 8px;font-size:11px;" onclick="playCacheAudio('${currentCeTarget}', '${escapeHtml(f.filename)}', this)">▶</button>
        </td>
        <td style="padding:8px 12px;max-width:240px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${escapeHtml(f.text || f.filename)}">
          ${displayText}
        </td>
        <td style="padding:8px 12px;font-size:12px;">
          ${speakerDisplay}
        </td>
        <td style="padding:8px 10px;text-align:center;">
          ${typeBadge}
        </td>
        <td style="padding:8px 10px;text-align:center;">
          ${hitBadge}
        </td>
        <td style="padding:8px 12px;color:var(--text-muted);font-size:12px;white-space:nowrap;">
          <div>${f.size_formatted}</div>
          <div style="font-size:10px;color:var(--text-dim);">${f.duration_str || '-'}</div>
        </td>
        <td style="padding:8px 12px;color:var(--text-muted);font-size:11px;white-space:nowrap;">
          ${f.mtime_str}
        </td>
        <td style="padding:8px 12px;text-align:right;white-space:nowrap;">
          <a href="/api/cache/audio/${currentCeTarget}/${encodeURIComponent(f.filename)}?download=1" download="${f.filename}" class="btn btn-secondary btn-sm" style="padding:3px 7px;font-size:11px;text-decoration:none;margin-right:4px;" title="WAVダウンロード">📥</a>
          <button type="button" class="btn btn-danger btn-sm" style="padding:3px 7px;font-size:11px;" onclick="deleteCacheFile('${currentCeTarget}', '${escapeHtml(f.filename)}')" title="削除">🗑️</button>
        </td>
      `;
      tbody.appendChild(tr);
    });
  } catch (e) {
    console.error("Failed to load cache files:", e);
    if (tbody) tbody.innerHTML = `<tr><td colspan="9" style="text-align:center;padding:24px;color:#ed4245;">一覧の取得に失敗しました</td></tr>`;
  }
}

function onCacheFileSelectChange(filename, checked) {
  if (checked) {
    ceSelectedFiles.add(filename);
  } else {
    ceSelectedFiles.delete(filename);
  }
  updateCeBatchDeleteBtn();
}
window.onCacheFileSelectChange = onCacheFileSelectChange;

function toggleSelectAllCacheFiles(checked) {
  const cbs = document.querySelectorAll(".ce-file-cb");
  cbs.forEach(cb => {
    cb.checked = checked;
    if (checked) {
      ceSelectedFiles.add(cb.value);
    } else {
      ceSelectedFiles.delete(cb.value);
    }
  });
  updateCeBatchDeleteBtn();
}
window.toggleSelectAllCacheFiles = toggleSelectAllCacheFiles;

function updateCeBatchDeleteBtn() {
  const btn = document.getElementById("ce-batch-delete-btn");
  if (!btn) return;
  const count = ceSelectedFiles.size;
  if (count > 0) {
    btn.style.display = "inline-flex";
    btn.disabled = false;
    btn.textContent = `🗑️ 選択した ${count}件を削除`;
  } else {
    btn.style.display = "none";
    btn.disabled = true;
    btn.textContent = "🗑️ 選択した 0件を削除";
  }
}

async function deleteSelectedCacheFiles() {
  const count = ceSelectedFiles.size;
  if (count === 0) return;
  if (!confirm(`選択された ${count} 件のキャッシュファイルをストレージから削除しますか？`)) {
    return;
  }

  const btn = document.getElementById("ce-batch-delete-btn");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "削除中...";
  }

  try {
    const res = await fetch("/api/cache/delete_batch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        guild_id: currentGuildId,
        target: currentCeTarget,
        filenames: Array.from(ceSelectedFiles)
      })
    });
    const data = await res.json();
    if (res.ok && data.success) {
      showToast(`${data.deleted_count} 件のキャッシュファイルを削除しました`, "success");
      ceSelectedFiles.clear();
      loadCacheExplorerFiles();
      loadStats(currentGuildId);
    } else {
      showToast(data.error || "一括削除に失敗しました", "error");
    }
  } catch (e) {
    console.error("Batch delete error:", e);
    showToast("一括削除中に通信エラーが発生しました", "error");
  } finally {
    updateCeBatchDeleteBtn();
  }
}
window.deleteSelectedCacheFiles = deleteSelectedCacheFiles;

function playCacheAudio(target, filename, btnEl) {
  if (currentPlayingAudio) {
    currentPlayingAudio.pause();
    currentPlayingAudio = null;
    if (currentPlayingBtn) {
      currentPlayingBtn.textContent = "▶ 試聴";
      currentPlayingBtn.className = "btn btn-secondary btn-sm play-btn";
    }
    if (currentPlayingBtn === btnEl) {
      currentPlayingBtn = null;
      return;
    }
  }

  const audioUrl = `/api/cache/audio/${target}/${encodeURIComponent(filename)}?t=${Date.now()}`;
  const audio = new Audio(audioUrl);
  btnEl.textContent = "⏹ 停止";
  btnEl.className = "btn btn-primary btn-sm play-btn";
  currentPlayingAudio = audio;
  currentPlayingBtn = btnEl;

  audio.onended = () => {
    btnEl.textContent = "▶ 試聴";
    btnEl.className = "btn btn-secondary btn-sm play-btn";
    currentPlayingAudio = null;
    currentPlayingBtn = null;
  };
  audio.onerror = () => {
    showToast("音声再生に失敗しました", "error");
    btnEl.textContent = "▶ 試聴";
    btnEl.className = "btn btn-secondary btn-sm play-btn";
    currentPlayingAudio = null;
    currentPlayingBtn = null;
  };

  audio.play().catch(e => {
    console.error("Audio play error:", e);
    showToast("再生を開始できませんでした", "error");
    btnEl.textContent = "▶ 試聴";
    btnEl.className = "btn btn-secondary btn-sm play-btn";
    currentPlayingAudio = null;
    currentPlayingBtn = null;
  });
}

async function deleteCacheFile(target, filename) {
  if (!confirm(`キャッシュファイル「${filename}」を削除しますか？`)) return;

  try {
    const res = await fetch(`/api/cache/file/${target}/${encodeURIComponent(filename)}?guild_id=${currentGuildId}`, {
      method: "DELETE"
    });
    const data = await res.json();
    if (res.ok && data.success) {
      showToast(`キャッシュファイルを削除しました (${filename})`, "success");
      loadCacheExplorerFiles();
      loadStats(currentGuildId);
    } else {
      showToast(data.error || "削除に失敗しました", "error");
    }
  } catch (e) {
    showToast("通信エラーが発生しました", "error");
  }
}

// --- 音声モデル & エンジン更新管理 ---
let modelDownloadPollTimer = null;

async function checkModelsStatus() {
  const btn = document.getElementById("check-models-btn");
  const totalBadge = document.getElementById("model-updater-total-badge");
  const tbody = document.getElementById("coeiroink-models-tbody");
  const chipsContainer = document.getElementById("engine-status-chips");

  if (btn) {
    btn.disabled = true;
    btn.textContent = "確認中... ⏳";
  }

  try {
    const res = await fetch(`/api/system/models/status?guild_id=${currentGuildId}`);
    if (res.status === 403) return;
    const data = await res.json();

    // 1. バッジ更新
    const vCounts = data.voice_counts || {};
    if (totalBadge) {
      totalBadge.textContent = `全 ${vCounts.total || 0} モデル登録済`;
    }

    // 2. エンジンステータスチップ
    if (chipsContainer && data.engines) {
      chipsContainer.innerHTML = "";
      const engineConfigs = [
        { key: "azure", label: "Azure Speech", badgeColor: "#0078d4", count: vCounts.azure || 0 },
        { key: "google", label: "Google Cloud TTS", badgeColor: "#ea4335", count: vCounts.google || 0 },
        { key: "edge", label: "Edge-TTS", badgeColor: "#107c41", count: vCounts.edge || 0 },
        { key: "voicevox", label: "VOICEVOX", badgeColor: "#23a55a", count: vCounts.voicevox || 0 },
        { key: "sharevox", label: "SHAREVOX", badgeColor: "#f0b232", count: vCounts.sharevox || 0 },
        { key: "coeiroink", label: "COEIROINK", badgeColor: "#eb459e", count: vCounts.coeiroink || 0 },
        { key: "openjtalk", label: "OpenJTalk", badgeColor: "#0ea5e9", count: vCounts.openjtalk || 0 },
      ];

      engineConfigs.forEach(cfg => {
        const eng = data.engines[cfg.key] || {};
        const isOnline = eng.available;
        const chip = document.createElement("div");
        chip.style.cssText = "display:flex;align-items:center;gap:6px;background:rgba(0,0,0,0.25);padding:6px 12px;border-radius:20px;font-size:12px;border:1px solid rgba(255,255,255,0.06);";
        chip.innerHTML = `
          <span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${isOnline ? '#23a55a' : '#ed4245'};"></span>
          <strong>${cfg.label}</strong>:
          <span class="badge" style="background:${cfg.badgeColor};color:white;font-size:10px;padding:2px 6px;">${cfg.count}話者</span>
          <span style="color:var(--text-dim);font-size:11px;">(${isOnline ? '稼働中' : '停止中'})</span>
        `;
        chipsContainer.appendChild(chip);
      });
    }

    // 3. COEIROINK公認モデル一覧
    const coe = data.coeiroink || {};
    const speakers = coe.speakers || [];
    if (tbody) {
      if (speakers.length === 0) {
        tbody.innerHTML = `<tr><td colspan="5" style="text-align:center;padding:20px;color:var(--text-muted);">モデル情報を取得できませんでした</td></tr>`;
      } else {
        tbody.innerHTML = "";
        speakers.forEach(sp => {
          const tr = document.createElement("tr");
          tr.style.borderBottom = "1px solid rgba(255,255,255,0.05)";

          let statusBadge = `<span class="badge" style="background:#23a55a;color:white;">導入済み</span>`;
          let actionBtn = `<button type="button" class="btn btn-secondary btn-sm" style="padding:3px 8px;font-size:11px;" onclick="triggerDownloadSpeaker('${sp.prefix}', '${sp.speakerName}')">再取得 🔄</button>`;

          if (!sp.is_installed) {
            statusBadge = `<span class="badge" style="background:#ed4245;color:white;">未導入</span>`;
            actionBtn = `<button type="button" class="btn btn-primary btn-sm" style="padding:3px 8px;font-size:11px;" onclick="triggerDownloadSpeaker('${sp.prefix}', '${sp.speakerName}')">ダウンロード 📥</button>`;
          } else if (!sp.is_complete) {
            statusBadge = `<span class="badge" style="background:#f0b232;color:white;">一部未導入</span>`;
            actionBtn = `<button type="button" class="btn btn-primary btn-sm" style="padding:3px 8px;font-size:11px;" onclick="triggerDownloadSpeaker('${sp.prefix}', '${sp.speakerName}')">追加スタイル取得 📥</button>`;
          }

          tr.innerHTML = `
            <td style="padding:8px 12px;"><strong>${escapeHtml(sp.speakerName)}</strong></td>
            <td style="padding:8px 12px;color:var(--text-muted);font-family:monospace;font-size:11px;">v${escapeHtml(sp.version)}</td>
            <td style="padding:8px 12px;">
              <span style="font-weight:600;">${sp.installed_styles_count}</span> / ${sp.total_styles_count} スタイル
            </td>
            <td style="padding:8px 12px;">${statusBadge}</td>
            <td style="padding:8px 12px;text-align:right;">${actionBtn}</td>
          `;
          tbody.appendChild(tr);
        });
      }
    }

    // ダウンロード中ならポーリング開始
    if (coe.progress && coe.progress.is_running) {
      startModelDownloadPolling();
    }
  } catch (e) {
    console.error("Failed to check models status:", e);
    showToast("モデル状態の確認に失敗しました", "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "最新状態を確認 🔍";
    }
  }
}

async function triggerDownloadSpeaker(prefix, spName) {
  if (!confirm(`キャラクター「${spName}」の全スタイルをダウンロード・配置しますか？`)) return;

  try {
    const res = await fetch(`/api/system/models/update?guild_id=${currentGuildId}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "speaker", prefix: prefix })
    });
    const data = await res.json();
    if (res.ok && data.success) {
      showToast(`「${spName}」のダウンロードを開始しました！`, "success");
      startModelDownloadPolling();
    } else {
      showToast(data.error || "ダウンロードの開始に失敗しました", "error");
    }
  } catch (e) {
    showToast("通信エラーが発生しました", "error");
  }
}

async function triggerDownloadAllModels() {
  if (!confirm("COEIROINKの全公認モデル（全14キャラクター・78スタイル）を一括ダウンロードしますか？\n（バックグラウンドで実行されます）")) return;

  try {
    const res = await fetch(`/api/system/models/update?guild_id=${currentGuildId}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "all" })
    });
    const data = await res.json();
    if (res.ok && data.success) {
      showToast("公認モデルの一括ダウンロードを開始しました！", "success");
      startModelDownloadPolling();
    } else {
      showToast(data.error || "開始に失敗しました", "error");
    }
  } catch (e) {
    showToast("通信エラーが発生しました", "error");
  }
}

function startModelDownloadPolling() {
  const container = document.getElementById("model-download-progress-container");
  if (container) container.style.display = "block";

  if (modelDownloadPollTimer) clearInterval(modelDownloadPollTimer);

  modelDownloadPollTimer = setInterval(async () => {
    try {
      const res = await fetch(`/api/system/models/progress?guild_id=${currentGuildId}`);
      if (!res.ok) return;
      const p = await res.json();

      const msgEl = document.getElementById("model-progress-msg");
      const pctEl = document.getElementById("model-progress-pct");
      const fillEl = document.getElementById("model-progress-fill");

      if (msgEl) msgEl.textContent = p.message || "ダウンロード処理中...";
      if (pctEl) pctEl.textContent = `${p.percent || 0}%`;
      if (fillEl) fillEl.style.width = `${p.percent || 0}%`;

      if (!p.is_running) {
        clearInterval(modelDownloadPollTimer);
        modelDownloadPollTimer = null;
        if (p.error) {
          showToast(`ダウンロード中にエラーが発生しました: ${p.error}`, "error");
        } else {
          showToast("モデルのダウンロードと反映が完了しました！🎉", "success");
          loadVoices();
          checkModelsStatus();
        }
        setTimeout(() => {
          if (container) container.style.display = "none";
        }, 4000);
      }
    } catch (e) {
      console.error("Progress poll error:", e);
    }
  }, 1500);
}

// --- MYCOEIROINK 配布音声ライブラリ管理 ---
let currentMyCoePage = 1;
let currentMyCoeTotalPages = 1;
let currentMyCoeSearchTimer = null;
let currentMyCoeInstalledUuids = new Set();
let myCoeSampleAudio = null;

async function loadMyCoeiroinkList(page = 1) {
  currentMyCoePage = page;
  const container = document.getElementById("mycoe-cards-grid");
  const searchInput = document.getElementById("mycoe-search-input");
  const filterSelect = document.getElementById("mycoe-filter-installed");
  const totalBadge = document.getElementById("mycoe-total-badge");
  const installedCountBadge = document.getElementById("mycoe-installed-count-badge");
  const syncedTimeEl = document.getElementById("mycoe-synced-time");
  const pageInfo = document.getElementById("mycoe-page-info");
  const prevBtn = document.getElementById("mycoe-prev-btn");
  const nextBtn = document.getElementById("mycoe-next-btn");

  const query = searchInput ? searchInput.value.trim() : "";

  if (container) {
    container.innerHTML = `<div style="text-align:center;padding:30px;color:var(--text-muted);grid-column:1/-1;">データを取得中... ⏳</div>`;
  }

  try {
    const url = `/api/mycoeiroink/list?page=${page}&limit=24&q=${encodeURIComponent(query)}`;
    const res = await fetch(url);
    if (!res.ok) {
      if (container) container.innerHTML = `<div style="text-align:center;padding:30px;color:#ff4757;grid-column:1/-1;">データの取得に失敗しました</div>`;
      return;
    }

    const normUuid = (u) => {
      if (!u) return "";
      const s = String(u).trim().toLowerCase().replace(/-/g, "");
      if (s.length === 32) {
        return `${s.slice(0, 8)}-${s.slice(8, 12)}-${s.slice(12, 16)}-${s.slice(16, 20)}-${s.slice(20)}`;
      }
      return String(u).trim().toLowerCase();
    };

    const data = await res.json();
    currentMyCoeTotalPages = data.total_pages || 1;
    currentMyCoeInstalledUuids = new Set((data.installed_uuids || []).map(u => normUuid(u)));

    if (totalBadge) {
      totalBadge.textContent = `${data.total} キャラクター`;
    }
    if (installedCountBadge) {
      installedCountBadge.style.display = "inline-block";
      installedCountBadge.textContent = `導入済: ${currentMyCoeInstalledUuids.size}`;
    }
    if (syncedTimeEl && data.last_synced_at) {
      const dt = new Date(data.last_synced_at * 1000);
      syncedTimeEl.textContent = `最終同期: ${dt.toLocaleDateString("ja-JP")} ${dt.toLocaleTimeString("ja-JP", {hour:"2-digit", minute:"2-digit"})}`;
    }
    if (pageInfo) {
      pageInfo.textContent = `${data.page} / ${currentMyCoeTotalPages} ページ (${data.total}件)`;
    }
    if (prevBtn) prevBtn.disabled = data.page <= 1;
    if (nextBtn) nextBtn.disabled = data.page >= currentMyCoeTotalPages;

    let items = data.items || [];
    const filter = filterSelect ? filterSelect.value : "all";
    if (filter === "installed") {
      items = items.filter(it => currentMyCoeInstalledUuids.has(normUuid(it.speaker_uuid)));
    } else if (filter === "not_installed") {
      items = items.filter(it => !currentMyCoeInstalledUuids.has(normUuid(it.speaker_uuid)));
    }

    renderMyCoeCards(items);
  } catch (e) {
    console.error("loadMyCoeiroinkList error:", e);
    if (container) container.innerHTML = `<div style="text-align:center;padding:30px;color:#ff4757;grid-column:1/-1;">通信エラーが発生しました</div>`;
  }
}

function renderMyCoeCards(items) {
  const container = document.getElementById("mycoe-cards-grid");
  if (!container) return;

  const normUuid = (u) => {
    if (!u) return "";
    const s = String(u).trim().toLowerCase().replace(/-/g, "");
    if (s.length === 32) {
      return `${s.slice(0, 8)}-${s.slice(8, 12)}-${s.slice(12, 16)}-${s.slice(16, 20)}-${s.slice(20)}`;
    }
    return String(u).trim().toLowerCase();
  };

  if (items.length === 0) {
    container.innerHTML = `<div style="text-align:center;padding:40px;color:var(--text-muted);grid-column:1/-1;">該当するキャラクターが見つかりませんでした</div>`;
    return;
  }

  container.innerHTML = items.map(it => {
    const isInstalled = currentMyCoeInstalledUuids.has(normUuid(it.speaker_uuid));
    const portraitHtml = it.portrait_url ? 
      `<img src="${escapeHtml(it.portrait_url)}" alt="${escapeHtml(it.speaker_name)}" style="width:52px;height:52px;border-radius:8px;object-fit:cover;background:rgba(0,0,0,0.3);flex-shrink:0;">` :
      `<div style="width:52px;height:52px;border-radius:8px;background:rgba(236,72,153,0.2);display:flex;align-items:center;justify-content:center;font-size:22px;flex-shrink:0;">🎙️</div>`;

    const statusBadge = isInstalled ? 
      `<span class="badge" style="background:#23a55a;color:white;font-size:10px;">🟢 導入済み</span>` :
      `<span class="badge" style="background:rgba(255,255,255,0.1);color:var(--text-muted);font-size:10px;">⚪ 未導入</span>`;

    // サンプル音声ボタン
    let samplesHtml = "";
    if (it.audio_samples && Object.keys(it.audio_samples).length > 0) {
      const sampleEntries = Object.entries(it.audio_samples);
      const firstSample = sampleEntries[0];
      const styleName = firstSample[0];
      const audioUrl = firstSample[1][0];
      if (audioUrl) {
        samplesHtml = `
          <button type="button" class="btn btn-secondary btn-sm" onclick="playMyCoeSample('${escapeHtml(audioUrl)}', this)" style="padding:2px 8px;font-size:11px;display:inline-flex;align-items:center;gap:4px;">
            <span>▶ 試聴 (${escapeHtml(styleName)})</span>
          </button>
        `;
      }
    }

    // スタイルバッジ
    const styles = it.styles || [];
    let stylesHtml = "";
    if (styles.length > 0) {
      const displayStyles = styles.slice(0, 3).map(s => `<span class="badge" style="background:rgba(255,255,255,0.06);font-size:10px;color:var(--text-muted);">${escapeHtml(s.style_name)}</span>`).join("");
      const moreCount = styles.length - 3;
      const moreHtml = moreCount > 0 ? `<span class="badge" style="background:rgba(255,255,255,0.06);font-size:10px;color:var(--text-dim);">+${moreCount}</span>` : "";
      stylesHtml = `<div style="display:flex;gap:4px;flex-wrap:wrap;margin-top:6px;">${displayStyles}${moreHtml}</div>`;
    }

        // 操作ボタン群 (自動導入 / 手動配布元 / ZIPアップロード)
        let actionsHtml = "";
        if (isInstalled) {
          actionsHtml = `
            <div style="display:flex;gap:4px;align-items:center;margin-left:auto;">
              <span style="font-size:11px;color:#23a55a;font-weight:600;">✓ 利用可能</span>
              <button type="button" class="btn btn-secondary btn-sm" onclick="openMyCoeUploadModal('${escapeHtml(it.speaker_uuid)}', '${escapeHtml(it.speaker_name)}')" style="padding:2px 8px;font-size:11px;" title="最新版のZIPで上書き更新">📁 更新</button>
            </div>
          `;
        } else if (it.auto_install_failed || it.is_manual_source) {
          actionsHtml = `
            <div style="display:flex;gap:4px;align-items:center;margin-left:auto;">
              ${it.url ? `<a href="${escapeHtml(it.url)}" target="_blank" rel="noopener" class="btn btn-secondary btn-sm" style="padding:2px 8px;font-size:11px;text-decoration:none;" title="BOOTH等の配布元を開く">🌐 配布先 ↗</a>` : ""}
              <button type="button" class="btn btn-primary btn-sm" onclick="openMyCoeUploadModal('${escapeHtml(it.speaker_uuid)}', '${escapeHtml(it.speaker_name)}')" style="padding:2px 8px;font-size:11px;" title="ダウンロードしたZIPを手動アップロード">📁 ZIP導入</button>
            </div>
          `;
        } else {
          actionsHtml = `
            <div style="display:flex;gap:4px;align-items:center;margin-left:auto;">
              <button type="button" class="btn btn-primary btn-sm" onclick="tryAutoInstallMyCoe('${escapeHtml(it.speaker_uuid)}', this)" style="padding:2px 8px;font-size:11px;background:#ec4899;border-color:#ec4899;" title="直リンクや共有URLから自動取得を試みる">⚡ 自動導入</button>
              <button type="button" class="btn btn-secondary btn-sm" onclick="openMyCoeUploadModal('${escapeHtml(it.speaker_uuid)}', '${escapeHtml(it.speaker_name)}')" style="padding:2px 8px;font-size:11px;" title="手動でZIPをアップロード">📁 ZIP</button>
            </div>
          `;
        }

        return `
          <div style="background:var(--bg-card-hover);border:1px solid ${isInstalled ? '#23a55a' : 'var(--border-color)'};border-radius:8px;padding:12px;display:flex;flex-direction:column;justify-content:space-between;transition:transform 0.15s, border-color 0.2s;" onmouseover="this.style.borderColor='#ec4899'" onmouseout="this.style.borderColor='${isInstalled ? '#23a55a' : 'var(--border-color)'}'">
            <div>
              <div style="display:flex;gap:10px;align-items:flex-start;">
                ${portraitHtml}
                <div style="flex:1;min-width:0;">
                  <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:6px;">
                    <h4 style="margin:0;font-size:14px;font-weight:700;color:var(--text-main);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">
                      ${escapeHtml(it.speaker_name)}
                    </h4>
                    ${statusBadge}
                  </div>
                  <div style="font-size:11px;color:var(--text-dim);margin-top:2px;">
                    ${escapeHtml(it.kana || "")}
                  </div>
                  <div style="font-size:10px;color:var(--text-dim);margin-top:4px;font-family:monospace;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;cursor:pointer;" title="クリックでUUIDをコピー" onclick="copyMyCoeUuid('${escapeHtml(it.speaker_uuid)}')">
                    UUID: ${escapeHtml(it.speaker_uuid)} 📋
                  </div>
                </div>
              </div>
              ${stylesHtml}
            </div>
            <div style="display:flex;justify-content:space-between;align-items:center;margin-top:10px;padding-top:8px;border-top:1px solid rgba(255,255,255,0.06);gap:6px;">
              ${samplesHtml}
              ${actionsHtml}
            </div>
          </div>
        `;
      }).join("");
    }

function onMyCoeSearchInput() {
  if (currentMyCoeSearchTimer) clearTimeout(currentMyCoeSearchTimer);
  currentMyCoeSearchTimer = setTimeout(() => {
    loadMyCoeiroinkList(1);
  }, 350);
}

function onMyCoeFilterChange() {
  loadMyCoeiroinkList(1);
}

function changeMyCoePage(delta) {
  const newPage = currentMyCoePage + delta;
  if (newPage >= 1 && newPage <= currentMyCoeTotalPages) {
    loadMyCoeiroinkList(newPage);
  }
}

async function syncMyCoeiroink() {
  const btn = document.getElementById("mycoe-sync-btn");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "同期中... ⏳";
  }
  try {
    const res = await fetch("/api/mycoeiroink/sync", { method: "POST" });
    const data = await res.json();
    if (res.ok) {
      showToast(`MYCOEIROINK情報を同期しました！（全 ${data.total_count} キャラクター）🎉`, "success");
      loadMyCoeiroinkList(1);
    } else {
      showToast(data.error || "同期に失敗しました", "error");
    }
  } catch (e) {
    console.error("syncMyCoeiroink error:", e);
    showToast("通信エラーが発生しました", "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "🔄 公式配布情報を一括同期";
    }
  }
}

function playMyCoeSample(audioUrl, btnEl) {
  if (!myCoeSampleAudio) {
    myCoeSampleAudio = new Audio();
  }

  if (!myCoeSampleAudio.paused && myCoeSampleAudio.src === audioUrl) {
    myCoeSampleAudio.pause();
    if (btnEl) btnEl.innerHTML = btnEl.innerHTML.replace("⏸️", "▶");
    return;
  }

  myCoeSampleAudio.src = audioUrl;
  myCoeSampleAudio.play().then(() => {
    if (btnEl) {
      const origHtml = btnEl.innerHTML;
      btnEl.innerHTML = btnEl.innerHTML.replace("▶", "⏸️");
      myCoeSampleAudio.onended = () => {
        btnEl.innerHTML = origHtml;
      };
      myCoeSampleAudio.onpause = () => {
        btnEl.innerHTML = origHtml;
      };
    }
  }).catch(e => {
    console.error("Audio preview failed:", e);
    showToast("サンプル音声の再生に失敗しました", "error");
  });
}

function copyMyCoeUuid(uuid) {
  if (navigator.clipboard) {
    navigator.clipboard.writeText(uuid).then(() => {
      showToast(`UUIDをコピーしました: ${uuid}`, "info");
    });
  } else {
    prompt("UUID:", uuid);
  }
}

// 自動導入の試行
async function tryAutoInstallMyCoe(uuid, btnEl) {
  if (!uuid) return;
  const originalText = btnEl ? btnEl.textContent : "";
  if (btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = "導入試行中... ⏳";
  }

  try {
    const res = await fetch("/api/mycoeiroink/install_auto", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ speaker_uuid: uuid })
    });
    const data = await res.json();
    if (res.ok && data.success) {
      showToast(data.message || "キャラクターの自動導入に成功しました！🎉", "success");
      await loadMyCoeiroinkList(currentMyCoePage);
      if (typeof loadVoices === "function") loadVoices();
    } else {
      showToast(data.message || data.error || "自動導入に失敗しました。手動でZIPをアップロードしてください。", "warning");
      await loadMyCoeiroinkList(currentMyCoePage);
    }
  } catch (e) {
    console.error("tryAutoInstallMyCoe error:", e);
    showToast("通信エラーが発生しました", "error");
  } finally {
    if (btnEl) {
      btnEl.disabled = false;
      btnEl.textContent = originalText || "⚡ 自動導入";
    }
  }
}

// ZIP手動アップロードモーダルの制御
let currentUploadSpeakerUuid = null;

function openMyCoeUploadModal(speakerUuid = null, speakerName = null) {
  currentUploadSpeakerUuid = speakerUuid || null;
  const modal = document.getElementById("mycoe-upload-modal");
  const infoBox = document.getElementById("mycoe-target-speaker-info");
  const nameEl = document.getElementById("mycoe-target-speaker-name");
  const uuidEl = document.getElementById("mycoe-target-speaker-uuid");
  const progressContainer = document.getElementById("mycoe-upload-progress-container");
  const progressBar = document.getElementById("mycoe-upload-progress-bar");
  const statusText = document.getElementById("mycoe-upload-status-text");

  if (progressContainer) progressContainer.style.display = "none";
  if (progressBar) {
    progressBar.style.width = "0%";
    progressBar.style.background = "#ec4899";
  }
  if (statusText) statusText.textContent = "アップロード・安全検証中...";

  if (speakerUuid && speakerName) {
    if (infoBox) infoBox.style.display = "block";
    if (nameEl) nameEl.textContent = speakerName;
    if (uuidEl) uuidEl.textContent = speakerUuid;
  } else {
    if (infoBox) infoBox.style.display = "none";
  }

  if (modal) modal.style.display = "flex";
}

function closeMyCoeUploadModal(event) {
  if (event && event.target && event.target.id !== "mycoe-upload-modal") return;
  const modal = document.getElementById("mycoe-upload-modal");
  if (modal) modal.style.display = "none";
  currentUploadSpeakerUuid = null;
}

function onMyCoeDragOver(e) {
  e.preventDefault();
  const zone = document.getElementById("mycoe-drop-zone");
  if (zone) {
    zone.style.borderColor = "#ec4899";
    zone.style.background = "rgba(236,72,153,0.15)";
  }
}

function onMyCoeDragLeave(e) {
  e.preventDefault();
  const zone = document.getElementById("mycoe-drop-zone");
  if (zone) {
    zone.style.borderColor = "rgba(255,255,255,0.2)";
    zone.style.background = "rgba(0,0,0,0.2)";
  }
}

function onMyCoeDrop(e) {
  e.preventDefault();
  onMyCoeDragLeave(e);
  if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length > 0) {
    uploadMyCoeZip(e.dataTransfer.files[0]);
  }
}

function onMyCoeFileSelected(files) {
  if (files && files.length > 0) {
    uploadMyCoeZip(files[0]);
  }
}

async function uploadMyCoeZip(file) {
  if (!file) return;
  if (!file.name.toLowerCase().endsWith(".zip")) {
    showToast("アップロードできるのはZIP形式のファイルのみです (.zip)", "error");
    return;
  }
  if (file.size > 2048 * 1024 * 1024) {
    showToast("ファイルサイズが上限 (2GB) を超過しています", "error");
    return;
  }

  const progressContainer = document.getElementById("mycoe-upload-progress-container");
  const progressBar = document.getElementById("mycoe-upload-progress-bar");
  const statusText = document.getElementById("mycoe-upload-status-text");
  const percentText = document.getElementById("mycoe-upload-percent-text");

  if (progressContainer) progressContainer.style.display = "block";
  if (progressBar) {
    progressBar.style.width = "5%";
    progressBar.style.background = "#ec4899";
  }

  // Cloudflare Tunnel の 100MB 制限を突破するため、20MB ごとのチャンクに分割して順次送信
  const CHUNK_SIZE = 20 * 1024 * 1024; // 20MB
  const totalChunks = Math.ceil(file.size / CHUNK_SIZE);
  const uploadId = "up_" + Date.now() + "_" + Math.random().toString(36).substring(2, 9);
  const speakerUuid = currentUploadSpeakerUuid || "";

  console.log(`[MYCOEIROINK] チャンク分割アップロード開始: ${file.name} (${(file.size / 1024 / 1024).toFixed(1)} MB, 全${totalChunks}パート)`);

  for (let i = 0; i < totalChunks; i++) {
    const start = i * CHUNK_SIZE;
    const end = Math.min(start + CHUNK_SIZE, file.size);
    const chunkBlob = file.slice(start, end);

    const formData = new FormData();
    formData.append("upload_id", uploadId);
    formData.append("chunk_index", i.toString());
    formData.append("total_chunks", totalChunks.toString());
    formData.append("filename", file.name);
    formData.append("speaker_uuid", speakerUuid);
    formData.append("chunk", chunkBlob, file.name);

    const chunkPctBase = Math.round((start / file.size) * 85);
    if (statusText) {
      statusText.textContent = `送信中... (${(start / 1024 / 1024).toFixed(1)} / ${(file.size / 1024 / 1024).toFixed(1)} MB - パート ${i + 1}/${totalChunks})`;
    }
    if (progressBar) progressBar.style.width = `${chunkPctBase}%`;
    if (percentText) percentText.textContent = `${chunkPctBase}%`;

    try {
      const res = await new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open("POST", "/api/mycoeiroink/upload/chunk", true);

        xhr.upload.onprogress = (e) => {
          if (e.lengthComputable) {
            const currentBytes = start + e.loaded;
            const pct = Math.min(85, Math.round((currentBytes / file.size) * 85));
            if (progressBar) progressBar.style.width = `${pct}%`;
            if (percentText) percentText.textContent = `${pct}%`;
            if (statusText) {
              statusText.textContent = `送信中... (${(currentBytes / 1024 / 1024).toFixed(1)} / ${(file.size / 1024 / 1024).toFixed(1)} MB - パート ${i + 1}/${totalChunks})`;
            }
          }
        };

        xhr.onload = () => {
          if (xhr.status >= 200 && xhr.status < 300) {
            try {
              resolve(JSON.parse(xhr.responseText));
            } catch (err) {
              reject(new Error("サーバー応答の解析に失敗しました"));
            }
          } else {
            let msg = `HTTPエラー (${xhr.status})`;
            try {
              const errObj = JSON.parse(xhr.responseText);
              if (errObj.error) msg = errObj.error;
            } catch (_) {
              if (xhr.status === 413) {
                msg = "Cloudflareの転送サイズ上限によりブロックされました";
              }
            }
            reject(new Error(msg));
          }
        };

        xhr.onerror = () => reject(new Error("通信エラーが発生しました"));
        xhr.send(formData);
      });

      // 最終チャンクのレスポンス処理
      if (i + 1 === totalChunks) {
        if (statusText) statusText.textContent = "全パート受信完了！サーバーで安全検証・モデル配置中... 🔒";
        if (progressBar) progressBar.style.width = "95%";
        if (percentText) percentText.textContent = "95%";

        // 成功完了
        if (progressBar) progressBar.style.width = "100%";
        if (percentText) percentText.textContent = "100%";
        if (statusText) statusText.textContent = "展開完了！🎉";

        showToast(res.message || "モデルZIPの安全展開・配置が完了しました！🎉", "success");
        setTimeout(() => {
          closeMyCoeUploadModal();
          loadMyCoeiroinkList(currentMyCoePage);
          if (typeof loadVoices === "function") loadVoices();
          if (typeof loadCharacterTerms === "function") loadCharacterTerms();
        }, 1200);
        return;
      }
    } catch (err) {
      console.error("[MYCOEIROINK Chunk Upload Error]", err);
      showToast(err.message, "error");
      if (statusText) statusText.textContent = `❌ エラー: ${err.message}`;
      if (progressBar) progressBar.style.background = "#ff4757";
      return;
    }
  }
}

// キャッシュ統計ダッシュボードサマリー集計のロード (D-2)
async function loadCacheStatsSummary() {
  try {
    const res = await fetch("/api/cache/stats/summary");
    if (!res.ok) return;
    const data = await res.json();
    if (!data.success) return;

    const dbSummary = data.db_summary || {};
    const l1 = data.l1_info || {};
    const disk = data.disk_info || {};

    // 1. 総ファイル数 & 容量
    const totalFiles = dbSummary.total_files || 0;
    const totalBytes = dbSummary.total_bytes || disk.total_disk_bytes || 0;
    const totalHits = dbSummary.total_hits || 0;

    const totalFilesEl = document.getElementById("cs-total-files");
    if (totalFilesEl) totalFilesEl.textContent = totalFiles.toLocaleString() + " 件";

    const totalBytesEl = document.getElementById("cs-total-bytes");
    if (totalBytesEl) totalBytesEl.textContent = `容量: ${(totalBytes / (1024 * 1024)).toFixed(1)} MB`;

    // 2. 累積ヒット数 & 効率バッジ
    const totalHitsEl = document.getElementById("cs-total-hits");
    if (totalHitsEl) totalHitsEl.textContent = totalHits.toLocaleString() + " 回";

    const effBadge = document.getElementById("cs-efficiency-badge");
    if (effBadge) {
      const totalAccess = totalFiles + totalHits;
      const rate = totalAccess > 0 ? ((totalHits / totalAccess) * 100).toFixed(1) : "0.0";
      effBadge.textContent = `ヒット効率: ${rate}%`;
    }

    // 3. L1 インメモリキャッシュ
    const l1ItemsEl = document.getElementById("cs-l1-items");
    if (l1ItemsEl) l1ItemsEl.textContent = `${l1.l1_items || 0} / ${l1.l1_max || 100} 件`;

    const l1BytesEl = document.getElementById("cs-l1-bytes");
    if (l1BytesEl) l1BytesEl.textContent = `メモリ: ${((l1.l1_bytes || 0) / 1024).toFixed(1)} KB`;

    // 4. 今月のTTSリクエスト
    const monthlyUsage = dbSummary.monthly_usage || {};
    let sumChars = 0;
    let sumReqs = 0;
    for (const p in monthlyUsage) {
      sumChars += monthlyUsage[p].characters || 0;
      sumReqs += monthlyUsage[p].requests || 0;
    }
    const monthlyReqsEl = document.getElementById("cs-monthly-reqs");
    if (monthlyReqsEl) monthlyReqsEl.textContent = sumReqs.toLocaleString() + " 回";
    const monthlyCharsEl = document.getElementById("cs-monthly-chars");
    if (monthlyCharsEl) monthlyCharsEl.textContent = `文字数: ${sumChars.toLocaleString()} 字`;

    // 5. プロバイダー別キャッシュ保有リスト
    const provsListEl = document.getElementById("cs-providers-list");
    if (provsListEl) {
      const providers = dbSummary.providers || {};
      if (Object.keys(providers).length === 0) {
        provsListEl.innerHTML = '<span style="color:var(--text-muted);">キャッシュデータなし</span>';
      } else {
        let html = '';
        for (const [p, stat] of Object.entries(providers)) {
          const mb = (stat.bytes / (1024 * 1024)).toFixed(1);
          html += `
            <div style="display:flex;justify-content:space-between;align-items:center;background:rgba(255,255,255,0.03);padding:4px 8px;border-radius:4px;">
              <span style="font-weight:600;text-transform:uppercase;color:var(--accent);">${p}</span>
              <span style="color:var(--text-dim);font-size:11px;">${stat.files.toLocaleString()} 件 (${mb} MB) / 🎯 ${stat.hits.toLocaleString()} hit</span>
            </div>
          `;
        }
        provsListEl.innerHTML = html;
      }
    }

    // 6. トップ単語リスト
    const topWordsListEl = document.getElementById("cs-top-words-list");
    if (topWordsListEl) {
      const topWords = dbSummary.top_words || [];
      if (topWords.length === 0) {
        topWordsListEl.innerHTML = '<span style="color:var(--text-muted);">キャッシュデータなし</span>';
      } else {
        let html = '';
        topWords.slice(0, 5).forEach((w, idx) => {
          const safeText = escapeHtml(w.text || "").slice(0, 20);
          html += `
            <div style="display:flex;justify-content:space-between;align-items:center;background:rgba(255,255,255,0.03);padding:4px 8px;border-radius:4px;">
              <span><strong style="color:var(--text-muted);font-size:10px;margin-right:4px;">#${idx + 1}</strong> "${safeText}"</span>
              <span class="badge" style="background:rgba(88,101,242,0.2);color:#5865f2;font-size:10px;">${w.hits.toLocaleString()} hits</span>
            </div>
          `;
        });
        topWordsListEl.innerHTML = html;
      }
    }

    // 投機的事前生成のステータスも連動更新
    loadSpeculativeCacheStatus();
  } catch (err) {
    console.warn("Failed to load cache stats summary:", err);
  }
}
window.loadCacheStatsSummary = loadCacheStatsSummary;

// キャッシュ整合性スキャン（破損・無音ファイルの検出・自己修復）
async function scanCacheIntegrity() {
  const btn = document.getElementById("cache-scan-btn");
  const resultCard = document.getElementById("cache-scan-result-card");
  const titleEl = document.getElementById("cache-scan-title");
  const badgeEl = document.getElementById("cache-scan-badge");
  const detailsEl = document.getElementById("cache-scan-details");

  if (btn) {
    btn.disabled = true;
    btn.textContent = "スキャン検査中... ⏳";
  }
  if (resultCard) {
    resultCard.style.display = "block";
    if (titleEl) titleEl.textContent = "🔍 キャッシュ整合性スキャン実行中...";
    if (badgeEl) {
      badgeEl.textContent = "検査中";
      badgeEl.style.background = "#5865f2";
    }
    if (detailsEl) detailsEl.innerHTML = "WAVヘッダー構造、破損ビット、無音振幅（実効サンプルでの最小振幅検知）を順次スキャン中...";
  }

  try {
    const res = await fetch(`/api/cache/scan?guild_id=${currentGuildId}`, { method: "POST" });
    const data = await res.json();
    if (res.ok && data.success) {
      const r = data.result;
      const hasIssue = (r.corrupted > 0 || r.silent > 0);
      if (badgeEl) {
        badgeEl.textContent = hasIssue ? `修復完了 (${r.removed}件削除)` : "全件健全 ✅";
        badgeEl.style.background = hasIssue ? "#f0b232" : "#23a55a";
      }
      if (titleEl) titleEl.textContent = `🔍 キャッシュ整合性スキャン完了 (全 ${r.total_scanned} 件スキャン)`;

      let detailsHtml = `<strong>健全ファイル:</strong> ${r.healthy} 件 | <strong>破損:</strong> ${r.corrupted} 件 | <strong>無音:</strong> ${r.silent} 件 | <strong>自動削除修復:</strong> ${r.removed} 件`;
      if (r.details && r.details.length > 0) {
        detailsHtml += `<div style="margin-top:8px;padding-top:8px;border-top:1px solid rgba(255,255,255,0.1);max-height:120px;overflow-y:auto;font-family:monospace;font-size:11px;">`;
        r.details.forEach(d => {
          detailsHtml += `<div>⚠️ ${d.filename}: ${d.reason}</div>`;
        });
        detailsHtml += `</div>`;
      }
      if (detailsEl) detailsEl.innerHTML = detailsHtml;
      showToast(`キャッシュスキャン完了: ${r.total_scanned}件検査 (健全: ${r.healthy}件, 修復削除: ${r.removed}件)`, "success");
      loadStats(currentGuildId);
    } else {
      if (badgeEl) {
        badgeEl.textContent = "エラー";
        badgeEl.style.background = "#ed4245";
      }
      if (detailsEl) detailsEl.textContent = data.error || "スキャンに失敗しました。";
      showToast(data.error || "スキャンに失敗しました", "error");
    }
  } catch (e) {
    showToast("通信エラーが発生しました", "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "キャッシュ健全性スキャン 🔍";
    }
  }
}

// --- ログビューア ---

async function loadLogs() {
  if (document.hidden) return;
  try {
    const sel = document.getElementById("log-type-select");
    const logType = sel ? sel.value : "bot";
    const res = await fetch(`/api/logs?type=${logType}&guild_id=${currentGuildId}`);
    const data = await res.json();
    const terminal = document.getElementById("log-terminal");
    if (terminal) {
      terminal.textContent = data.logs.join("");
      terminal.scrollTop = terminal.scrollHeight;
    }
  } catch (e) {
    console.error("Failed to load logs:", e);
  }
}

function toggleLogAutoRefresh(checkbox) {
  if (logInterval) {
    clearInterval(logInterval);
    logInterval = null;
  }
  if (checkbox && checkbox.checked) {
    logInterval = setInterval(loadLogs, 3000);
  }
}

// --- 分散ワーカーノード リアルタイムログ ---
let currentWorkerLogTarget = "agent";
let workerLogInterval = null;
let _workerLogNodesSynced = false;

async function syncWorkerLogNodes() {
  if (_workerLogNodesSynced) return;
  const selNode = document.getElementById("worker-log-node-select");
  if (!selNode) return;
  try {
    const res = await fetch("/api/worker/logs?mode=list");
    const data = await res.json();
    if (data.success && Array.isArray(data.workers)) {
      _workerLogNodesSynced = true;
      const existing = new Set(Array.from(selNode.options).map(o => o.value));
      for (const w of data.workers) {
        if (w.node_id && !existing.has(w.node_id)) {
          const opt = document.createElement("option");
          opt.value = w.node_id;
          opt.textContent = w.label || w.hostname || w.node_id.replace(/^worker_/, "");
          selNode.appendChild(opt);
          existing.add(w.node_id);
        }
      }
    }
  } catch (e) {
    // 静的オプションがあるためフォールバック
  }
}

async function loadWorkerLogs(forceRefresh = false) {
  if (document.hidden && !forceRefresh) return;
  syncWorkerLogNodes();
  const selNode = document.getElementById("worker-log-node-select");
  const terminal = document.getElementById("worker-log-terminal");
  const badge = document.getElementById("worker-log-status-badge");
  if (!selNode || !terminal) return;

  const nodeId = selNode.value;
  if (!nodeId) return;

  if (badge) {
    badge.textContent = forceRefresh ? "同期中..." : "取得中...";
    badge.style.background = "#faa61a";
  }

  try {
    const url = `/api/worker/logs?node_id=${encodeURIComponent(nodeId)}&target=${encodeURIComponent(currentWorkerLogTarget)}&lines=150${forceRefresh ? '&refresh=1' : ''}`;
    const res = await fetch(url);
    const data = await res.json();

    if (data.success && Array.isArray(data.lines)) {
      if (data.lines.length === 0) {
        terminal.textContent = "(ログはまだありません)";
      } else {
        terminal.textContent = data.lines.join("\n");
        terminal.scrollTop = terminal.scrollHeight;
      }
      if (badge) {
        const timeStr = new Date().toLocaleTimeString();
        badge.textContent = `OK (${timeStr})`;
        badge.style.background = "#2ecc71";
      }
    } else {
      terminal.textContent = `エラー: ${data.error || "ログを取得できませんでした。"}`;
      if (badge) {
        badge.textContent = "取得エラー";
        badge.style.background = "#ed4245";
      }
    }
  } catch (err) {
    terminal.textContent = `通信エラー: ${err.message}`;
    if (badge) {
      badge.textContent = "通信エラー";
      badge.style.background = "#ed4245";
    }
  }
}

function switchWorkerLogTarget(target) {
  currentWorkerLogTarget = target;
  const targets = ["agent", "voicevox", "coeiroink", "sharevox"];
  for (const t of targets) {
    const btn = document.getElementById(`wlog-tab-${t}`);
    if (btn) {
      if (t === target) {
        btn.className = "btn btn-sm btn-primary";
      } else {
        btn.className = "btn btn-sm btn-secondary";
      }
    }
  }
  loadWorkerLogs(false);
}

function onWorkerLogNodeChanged() {
  loadWorkerLogs(false);
}

function toggleWorkerLogAutoRefresh(checkbox) {
  if (workerLogInterval) {
    clearInterval(workerLogInterval);
    workerLogInterval = null;
  }
  if (checkbox && checkbox.checked) {
    loadWorkerLogs(false);
    workerLogInterval = setInterval(() => loadWorkerLogs(false), 5000);
  }
}

function escapeHtml(str) {
  if (str === null || str === undefined) return "";
  const s = String(str);
  return s.replace(/[&<>'"]/g, 
    tag => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' }[tag] || tag)
  );
}

// インラインHTML属性 (onclick等) から確実に呼び出せるようグローバルに公開
window.openDictBatchImportModal = openDictBatchImportModal;
window.closeDictBatchImportModal = closeDictBatchImportModal;
window.onDictBatchInputChanged = onDictBatchInputChanged;
window.executeDictBatchImport = executeDictBatchImport;
window.openUserImportModal = openUserImportModal;
window.closeUserImportModal = closeUserImportModal;
window.executeUserImport = executeUserImport;
window.onGuildChanged = onGuildChanged;
window.filterDictionary = filterDictionary;
window.addDictWord = addDictWord;
window.deleteDictWord = deleteDictWord;
window.saveVoiceSettings = saveVoiceSettings;
window.testPreviewAudio = testPreviewAudio;
window.saveBotConfig = saveBotConfig;
window.purgeCache = purgeCache;
window.loadLogs = loadLogs;
window.toggleLogAutoRefresh = toggleLogAutoRefresh;
window.loadWorkerLogs = loadWorkerLogs;
window.switchWorkerLogTarget = switchWorkerLogTarget;
window.onWorkerLogNodeChanged = onWorkerLogNodeChanged;
window.toggleWorkerLogAutoRefresh = toggleWorkerLogAutoRefresh;
window.loadGuildChannels = loadGuildChannels;
window.startEditDictWord = startEditDictWord;
window.saveEditDictWord = saveEditDictWord;
window.cancelEditDictWord = cancelEditDictWord;
window.switchCacheExplorerTarget = switchCacheExplorerTarget;
window.onCacheExplorerSearch = onCacheExplorerSearch;
window.prevCacheExplorerPage = prevCacheExplorerPage;
window.nextCacheExplorerPage = nextCacheExplorerPage;
window.loadCacheExplorerFiles = loadCacheExplorerFiles;
window.playCacheAudio = playCacheAudio;
window.deleteCacheFile = deleteCacheFile;
window.deleteSelectedCacheFiles = deleteSelectedCacheFiles;
window.toggleSelectAllCacheFiles = toggleSelectAllCacheFiles;
window.onCacheFileSelectChange = onCacheFileSelectChange;
window.checkModelsStatus = checkModelsStatus;
window.triggerDownloadSpeaker = triggerDownloadSpeaker;
window.triggerDownloadAllModels = triggerDownloadAllModels;

// --- ヘルプ・キャラクター個別規約テーブル ---
let CHARACTER_TERMS_DATA = [
  { name: "四国めたん", credit: "VOICEVOX:四国めたん", creator: "SSS合同会社", url: "https://zunko.jp/guideline.html" },
  { name: "ずんだもん", credit: "VOICEVOX:ずんだもん", creator: "SSS合同会社", url: "https://zunko.jp/guideline.html" },
  { name: "春日部つむぎ", credit: "VOICEVOX:春日部つむぎ", creator: "春日部つむぎ公式", url: "https://tsumugi-official.studio.site/rule" },
  { name: "雨晴はう", credit: "VOICEVOX:雨晴はう", creator: "雨晴はう公式", url: "https://ameharehau.wixsite.com/website/guideline" },
  { name: "波音リツ", credit: "VOICEVOX:波音リツ", creator: "Canon", url: "http://canon-voice.sakura.ne.jp/kiyaku.html" },
  { name: "玄野武宏", credit: "VOICEVOX:玄野武宏", creator: "VIRVOX PROJECT", url: "https://virvoxproject.wixsite.com/official/terms" },
  { name: "白上虎太郎", credit: "VOICEVOX:白上虎太郎", creator: "VIRVOX PROJECT", url: "https://virvoxproject.wixsite.com/official/terms" },
  { name: "青山龍星", credit: "VOICEVOX:青山龍星", creator: "VIRVOX PROJECT", url: "https://virvoxproject.wixsite.com/official/terms" },
  { name: "冥鳴ひまり", credit: "VOICEVOX:冥鳴ひまり", creator: "冥鳴ひまり公式", url: "https://meimeihimari.wixsite.com/himari" },
  { name: "九州そら", credit: "VOICEVOX:九州そら", creator: "SSS合同会社", url: "https://zunko.jp/guideline.html" },
  { name: "もち子さん", credit: "VOICEVOX:もち子さん", creator: "明日葉友恵", url: "https://vturing.fanbox.cc/posts/2622748" },
  { name: "剣崎雌雄", credit: "VOICEVOX:剣崎雌雄", creator: "VIRVOX PROJECT", url: "https://virvoxproject.wixsite.com/official/terms" },
  { name: "WhiteCUL", credit: "VOICEVOX:WhiteCUL", creator: "CUL PROJECT", url: "https://www.jcm-cul.jp/whitecul/" },
  { name: "後鬼", credit: "VOICEVOX:後鬼", creator: "VIRVOX PROJECT", url: "https://virvoxproject.wixsite.com/official/terms" },
  { name: "No.7", credit: "VOICEVOX:No.7", creator: "SEVEN", url: "https://suzushiro-no7.tumblr.com/terms" },
  { name: "ちび式じい", credit: "VOICEVOX:ちび式じい", creator: "VIRVOX PROJECT", url: "https://virvoxproject.wixsite.com/official/terms" },
  { name: "櫻歌ミコ", credit: "VOICEVOX:櫻歌ミコ", creator: "櫻歌ミコ公式", url: "https://miko35.info/terms/" },
  { name: "小夜/SAYO", credit: "VOICEVOX:小夜/SAYO", creator: "小夜公式", url: "https://315sayo.fanbox.cc/posts/3424103" },
  { name: "ナースロボ＿タイプＴ", credit: "VOICEVOX:ナースロボ＿タイプＴ", creator: "VIRVOX PROJECT", url: "https://virvoxproject.wixsite.com/official/terms" },
  { name: "†聖騎士 紅桜†", credit: "VOICEVOX:†聖騎士 紅桜†", creator: "VIRVOX PROJECT", url: "https://virvoxproject.wixsite.com/official/terms" },
  { name: "雀松朱司", credit: "VOICEVOX:雀松朱司", creator: "VIRVOX PROJECT", url: "https://virvoxproject.wixsite.com/official/terms" },
  { name: "麒ヶ島宗麟", credit: "VOICEVOX:麒ヶ島宗麟", creator: "VIRVOX PROJECT", url: "https://virvoxproject.wixsite.com/official/terms" },
  { name: "春歌ナナ", credit: "VOICEVOX:春歌ナナ", creator: "ななひら", url: "http://haruka-nana.sakura.ne.jp/" },
  { name: "猫使アル", credit: "VOICEVOX:猫使アル", creator: "猫使公式", url: "https://necousa-official.jimdofree.com/" },
  { name: "猫使ビィ", credit: "VOICEVOX:猫使ビィ", creator: "猫使公式", url: "https://necousa-official.jimdofree.com/" },
  { name: "中国うさぎ", credit: "VOICEVOX:中国うさぎ", creator: "SSS合同会社", url: "https://zunko.jp/guideline.html" },
  { name: "栗田まろん", credit: "VOICEVOX:栗田まろん", creator: "VIRVOX PROJECT", url: "https://virvoxproject.wixsite.com/official/terms" },
  { name: "あいえるたん", credit: "VOICEVOX:あいえるたん", creator: "株式会社インフィニットループ", url: "https://www.infiniteloop.co.jp/special/iltan/" },
  { name: "満別花丸", credit: "VOICEVOX:満別花丸", creator: "VIRVOX PROJECT", url: "https://virvoxproject.wixsite.com/official/terms" },
  { name: "琴詠ニア", credit: "VOICEVOX:琴詠ニア", creator: "VIRVOX PROJECT", url: "https://virvoxproject.wixsite.com/official/terms" },
  // --- SHAREVOX ---
  { name: "小春音アミ (SHAREVOX)", credit: "SHAREVOX:小春音アミ", creator: "小春音アミ公式", url: "https://sharevox.app/characters/ami" },
  { name: "つくよみちゃん (SHAREVOX)", credit: "SHAREVOX:つくよみちゃん", creator: "夢前黎", url: "https://tyc.rei-yumesaki.net/material/rules/" },
  { name: "らごぱすブラック (SHAREVOX)", credit: "SHAREVOX:らごぱすブラック", creator: "SHAREVOX Project", url: "https://sharevox.app/terms" },
  { name: "らごぱすホワイト (SHAREVOX)", credit: "SHAREVOX:らごぱすホワイト", creator: "SHAREVOX Project", url: "https://sharevox.app/terms" },
  { name: "白痴ー/黒聡鵜月 (SHAREVOX)", credit: "SHAREVOX:白痴ー/黒聡鵜月", creator: "SHAREVOX Project", url: "https://sharevox.app/terms" },
  { name: "Yくん/開発者 (SHAREVOX)", credit: "SHAREVOX:Yくん/開発者", creator: "SHAREVOX Project", url: "https://sharevox.app/terms" },
  { name: "風花ゆき (SHAREVOX)", credit: "SHAREVOX:風花ゆき", creator: "SHAREVOX Project", url: "https://sharevox.app/terms" },
  { name: "安倍広葉 (SHAREVOX)", credit: "SHAREVOX:安倍広葉", creator: "SHAREVOX Project", url: "https://sharevox.app/terms" },
  { name: "鈴乃 (SHAREVOX)", credit: "SHAREVOX:鈴乃", creator: "SHAREVOX Project", url: "https://sharevox.app/terms" },
  // --- COEIROINK ---
  { name: "つくよみちゃん (COEIROINK)", credit: "COEIROINK:つくよみちゃん", creator: "夢前黎", url: "https://tyc.rei-yumesaki.net/material/rules/" },
  { name: "MANA (COEIROINK)", credit: "COEIROINK:MANA", creator: "鹿仲茉菜", url: "https://coeiroink.com/character/official/mana" },
  { name: "KANA (COEIROINK)", credit: "COEIROINK:KANA", creator: "眞中佳奈", url: "https://coeiroink.com/character/official/kana" },
  { name: "おふとんP (COEIROINK)", credit: "COEIROINK:おふとんP", creator: "おふとんP", url: "https://coeiroink.com/character/official/ofuton-p" },
  { name: "アメノちゃん (COEIROINK)", credit: "COEIROINK:アメノちゃん", creator: "アメノちゃん公式", url: "https://coeiroink.com/character/official/ameno" },
  { name: "ディアちゃん (COEIROINK)", credit: "COEIROINK:ディアちゃん", creator: "ディアちゃん公式", url: "https://coeiroink.com/character/official/dia" },
  { name: "アルマちゃん (COEIROINK)", credit: "COEIROINK:アルマちゃん", creator: "アルマちゃん公式", url: "https://coeiroink.com/character/official/arma" },
  { name: "リリンちゃん (COEIROINK)", credit: "COEIROINK:リリンちゃん", creator: "リリンちゃん公式", url: "https://coeiroink.com/character/official/lilin" },
  { name: "クロワちゃん (COEIROINK)", credit: "COEIROINK:クロワちゃん", creator: "クロワちゃん公式", url: "https://coeiroink.com/character/official/croix" },
  { name: "アンジーさん (COEIROINK)", credit: "COEIROINK:アンジーさん", creator: "アンジーさん公式", url: "https://coeiroink.com/character/official/andzie" },
  { name: "AI声優-朱花 (COEIROINK)", credit: "COEIROINK:AI声優-朱花", creator: "AI声優公式", url: "https://coeiroink.com/character/official/ayaka" },
  { name: "AI声優-青葉 (COEIROINK)", credit: "COEIROINK:AI声優-青葉", creator: "AI声優公式", url: "https://coeiroink.com/character/official/aoba" },
  { name: "AI声優-銀芽 (COEIROINK)", credit: "COEIROINK:AI声優-銀芽", creator: "AI声優公式", url: "https://coeiroink.com/character/official/ginga" },
  { name: "AI声優-金苗 (COEIROINK)", credit: "COEIROINK:AI声優-金苗", creator: "AI声優公式", url: "https://coeiroink.com/character/official/kanae" },
  // --- MYCOEIROINK ---
  { name: "あみたろ (MYCOEIROINK)", credit: "COEIROINK:あみたろ", creator: "あみたろの声素材工房", url: "https://www14.big.or.jp/~amiami/happy/" },
  { name: "松嘩りすく (MYCOEIROINK)", credit: "COEIROINK:松嘩りすく", creator: "りすく工房", url: "https://lit.link/riskmatuka" },
  // --- OpenJTalk ---
  { name: "メイ (OpenJTalk)", credit: "Open JTalk:メイ", creator: "名古屋工業大学 MMDAgent", url: "https://www.mmdagent.jp/" },
  { name: "たくみ (OpenJTalk)", credit: "Open JTalk:たくみ", creator: "名古屋工業大学 MMDAgent", url: "https://www.mmdagent.jp/" },
  { name: "名工大 男声 (OpenJTalk)", credit: "Open JTalk:nitech_jp_atr503_m001", creator: "名古屋工業大学 / ATR", url: "http://open-jtalk.sourceforge.net/" },
  { name: "ゆっくり風 (OpenJTalk)", credit: "Open JTalk (機械調)", creator: "名古屋工業大学 MMDAgent", url: "http://open-jtalk.sourceforge.net/" }
];

async function loadCharacterTerms() {
  try {
    const res = await fetch("/api/character_terms");
    if (res.ok) {
      const data = await res.json();
      if (data && Array.isArray(data.terms)) {
        CHARACTER_TERMS_DATA = data.terms;
        renderCharacterTermsTable();
      }
    }
  } catch (e) {
    console.debug("Failed to load dynamic character terms:", e);
  }
}

let termsFilterQuery = "";

function onTermsSearchInput(query) {
  termsFilterQuery = (query || "").trim().toLowerCase();
  renderCharacterTermsTable();
}

function renderCharacterTermsTable() {
  const tbody = document.getElementById("character-terms-tbody");
  if (!tbody) return;

  const filtered = CHARACTER_TERMS_DATA.filter(c => {
    if (!termsFilterQuery) return true;
    return c.name.toLowerCase().includes(termsFilterQuery) ||
           c.creator.toLowerCase().includes(termsFilterQuery) ||
           c.credit.toLowerCase().includes(termsFilterQuery);
  });

  if (filtered.length === 0) {
    tbody.innerHTML = `
      <tr>
        <td colspan="4" style="text-align:center;padding:24px;color:var(--text-dim);">
          🔍 「${escapeHtml(termsFilterQuery)}」に一致するキャラクターは見つかりませんでした。
        </td>
      </tr>
    `;
    return;
  }

  tbody.innerHTML = filtered.map(c => `
    <tr style="border-bottom:1px solid var(--border-color);transition:background 0.2s;" onmouseover="this.style.background='var(--bg-card-hover)'" onmouseout="this.style.background='transparent'">
      <td style="padding:10px 12px;font-weight:600;color:var(--text-main);">${escapeHtml(c.name)}</td>
      <td style="padding:10px 12px;"><code style="background:var(--bg-body);padding:3px 6px;border-radius:4px;font-size:12px;color:#23a55a;">${escapeHtml(c.credit)}</code></td>
      <td style="padding:10px 12px;color:var(--text-muted);">${escapeHtml(c.creator)}</td>
      <td style="padding:10px 12px;text-align:center;">
        <a href="${safeExternalUrl(c.url)}" target="_blank" rel="noopener" class="btn btn-secondary btn-sm" style="padding:4px 10px;font-size:11px;text-decoration:none;display:inline-flex;align-items:center;gap:4px;">
          公式規約 ↗
        </a>
      </td>
    </tr>
  `).join("");
}

window.onTermsSearchInput = onTermsSearchInput;
window.renderCharacterTermsTable = renderCharacterTermsTable;
window.openDictBatchImportModal = openDictBatchImportModal;
window.closeDictBatchImportModal = closeDictBatchImportModal;
window.onDictBatchInputChanged = onDictBatchInputChanged;
window.executeDictBatchImport = executeDictBatchImport;
window.onDictConflictChange = onDictConflictChange;
window.setAllDictConflicts = setAllDictConflicts;
window.loadMyCoeiroinkList = loadMyCoeiroinkList;
window.syncMyCoeiroink = syncMyCoeiroink;
window.onMyCoeSearchInput = onMyCoeSearchInput;
window.onMyCoeFilterChange = onMyCoeFilterChange;
window.changeMyCoePage = changeMyCoePage;
window.playMyCoeSample = playMyCoeSample;
window.copyMyCoeUuid = copyMyCoeUuid;
window.triggerDisasterTest = triggerDisasterTest;
window.updateDisasterVolumeVal = updateDisasterVolumeVal;
window.setDisasterVolumePreset = setDisasterVolumePreset;
window.filterVoiceGender = filterVoiceGender;
window.selectVoiceDetail = selectVoiceDetail;
window.renderVoiceChips = renderVoiceChips;
window.updateVolumeVal = updateVolumeVal;
window.updateSpeedVal = updateSpeedVal;
window.updatePitchVal = updatePitchVal;
window.tryAutoInstallMyCoe = tryAutoInstallMyCoe;
window.openMyCoeUploadModal = openMyCoeUploadModal;
window.closeMyCoeUploadModal = closeMyCoeUploadModal;
window.onMyCoeDragOver = onMyCoeDragOver;
window.onMyCoeDragLeave = onMyCoeDragLeave;
window.onMyCoeDrop = onMyCoeDrop;
window.onMyCoeFileSelected = onMyCoeFileSelected;
window.resetPitchSpeedDefault = resetPitchSpeedDefault;
window.loadCharacterTerms = loadCharacterTerms;

// --- 管理者専用: メンバー音声設定管理 ---

var MEMBER_VOICES_DATA = [];
var memberVoiceFilterQuery = "";
var memberEditAudio = new Audio();

async function loadMemberVoices(guildId = null) {
  const targetGid = guildId || currentGuildId;
  if (!targetGid) return;

  const tbody = document.getElementById("member-voices-table-body");
  if (tbody) {
    tbody.innerHTML = `<tr><td colspan="6" style="text-align:center;padding:32px;color:var(--text-muted);"><div class="loading-spinner"></div> メンバーの音声設定を読み込み中...</td></tr>`;
  }

  let users = null;
  try {
    const res = await fetch(`/api/admin/guild_users?guild_id=${targetGid}`);
    if (res.status === 403) {
      currentGuildPerms.has_role = false;
      currentGuildPerms.is_admin = false;
      updatePermissionsUI();
      return;
    }
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      showToast(err.error || "メンバー設定の取得に失敗しました", "error");
      if (tbody) {
        tbody.innerHTML = `<tr><td colspan="6" style="text-align:center;padding:24px;color:#ff4757;">⚠️ 取得エラー: ${escapeHtml(err.error || "読み込み失敗")}</td></tr>`;
      }
      return;
    }
    const data = await res.json();
    users = Array.isArray(data.users) ? data.users : [];
  } catch (e) {
    console.error("Failed to fetch member voices from API:", e);
    if (tbody) {
      tbody.innerHTML = `<tr><td colspan="6" style="text-align:center;padding:24px;color:#ff4757;">⚠️ サーバーとの通信に失敗しました。再読み込みをお試しください。</td></tr>`;
    }
    return;
  }

  try {
    MEMBER_VOICES_DATA = users;
    renderMemberVoicesTable();
  } catch (e) {
    console.error("Failed to render member voices table:", e);
    if (tbody) {
      tbody.innerHTML = `<tr><td colspan="6" style="text-align:center;padding:24px;color:#ff4757;">⚠️ 表示処理中にエラーが発生しました: ${escapeHtml(e.message || String(e))}</td></tr>`;
    }
  }
}

function onMemberVoiceSearchInput(query) {
  memberVoiceFilterQuery = (query || "").trim().toLowerCase();
  renderMemberVoicesTable();
}

function renderMemberVoicesTable() {
  const tbody = document.getElementById("member-voices-table-body");
  const countBadge = document.getElementById("member-voices-count-badge");
  if (!tbody) return;

  const totalCount = MEMBER_VOICES_DATA.length;
  if (countBadge) {
    countBadge.textContent = `👥 設定済みメンバー: ${totalCount}名`;
  }

  if (totalCount === 0) {
    tbody.innerHTML = `
      <tr>
        <td colspan="6" style="text-align:center;padding:48px 16px;color:var(--text-muted);">
          <div style="font-size:32px;margin-bottom:8px;">👥</div>
          <div style="font-weight:600;font-size:15px;color:var(--text-light);margin-bottom:4px;">個人設定を持つメンバーはいません</div>
          <div style="font-size:13px;">このサーバーでBotを利用して発言したメンバーや、WebUIで個人設定を保存したメンバーの設定がここに表示されます。</div>
        </td>
      </tr>
    `;
    return;
  }

  const filtered = MEMBER_VOICES_DATA.filter(u => {
    if (!u) return false;
    if (!memberVoiceFilterQuery) return true;
    const q = memberVoiceFilterQuery;
    const nameMatch = (u.display_name || "").toLowerCase().includes(q) || (u.username || "").toLowerCase().includes(q);
    const idMatch = (u.user_id || "").includes(q);
    const v = u.voice || {};
    const voiceMatch = (v.speaker_name || "").toLowerCase().includes(q) || (v.provider || "").toLowerCase().includes(q);
    return nameMatch || idMatch || voiceMatch;
  });

  if (filtered.length === 0) {
    tbody.innerHTML = `
      <tr>
        <td colspan="6" style="text-align:center;padding:36px;color:var(--text-muted);">
          「${escapeHtml(memberVoiceFilterQuery)}」に一致するメンバーは見つかりませんでした。
        </td>
      </tr>
    `;
    return;
  }

  tbody.innerHTML = filtered.map(u => {
    const v = u.voice || {};
    const provBadgeColor = getProviderBadgeColor(v.provider || "UNKNOWN");
    const speedText = `${Number(v.speed !== undefined ? v.speed : 1.0).toFixed(2)}x`;
    const pitchText = v.pitch || "0%";
    const volumePercent = Math.round((v.volume !== undefined ? v.volume : 0.8) * 100);
    const inGuildBadge = u.is_in_guild 
      ? '<span class="badge" style="background:rgba(46,204,113,0.15);color:#2ecc71;font-size:10px;padding:2px 6px;">サーバー在室</span>'
      : '<span class="badge" style="background:rgba(149,165,166,0.15);color:#95a5a6;font-size:10px;padding:2px 6px;">退室済み</span>';

    const safeUid = String(u.user_id || "").replace(/[^0-9]/g, "");
    const avatarHtml = u.avatar_url
      ? `
        <div style="position:relative;width:38px;height:38px;flex-shrink:0;">
          <img src="${escapeHtml(u.avatar_url)}" alt="Avatar" loading="lazy" style="width:38px;height:38px;border-radius:50%;border:1px solid rgba(255,255,255,0.18);object-fit:cover;display:block;" onerror="this.style.display='none';this.nextElementSibling.style.display='flex';" />
          <div style="display:none;width:38px;height:38px;border-radius:50%;background:rgba(255,255,255,0.08);border:1px solid rgba(255,255,255,0.12);align-items:center;justify-content:center;font-size:18px;">👤</div>
        </div>
      `
      : `
        <div style="width:38px;height:38px;border-radius:50%;background:rgba(255,255,255,0.08);border:1px solid rgba(255,255,255,0.12);display:flex;align-items:center;justify-content:center;font-size:18px;flex-shrink:0;">👤</div>
      `;

    return `
      <tr style="border-bottom:1px solid rgba(255,255,255,0.05);transition:background 0.2s;" onmouseover="this.style.background='rgba(255,255,255,0.02)'" onmouseout="this.style.background='transparent'">
        <td style="padding:12px 14px;">
          <div style="display:flex;align-items:center;gap:12px;">
            ${avatarHtml}
            <div style="overflow:hidden;">
              <div style="display:flex;align-items:center;gap:6px;">
                <span style="font-weight:700;font-size:14px;color:var(--text-light);">${escapeHtml(u.display_name || u.username || u.user_id)}</span>
                ${inGuildBadge}
              </div>
              <div style="font-size:11px;color:var(--text-muted);font-family:monospace;">
                @${escapeHtml(u.username || u.user_id)} <span style="opacity:0.6;">(${escapeHtml(u.user_id)})</span>
              </div>
            </div>
          </div>
        </td>
        <td style="padding:12px 14px;">
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <span class="badge" style="background:${provBadgeColor};color:white;font-size:10px;padding:2px 6px;">
              ${escapeHtml(v.provider || "UNKNOWN")}
            </span>
            <span style="font-weight:600;font-size:13px;color:var(--text-light);">
              ${escapeHtml(v.speaker_name || v.speaker_id || "デフォルト")}
            </span>
          </div>
        </td>
        <td style="padding:12px 14px;">
          <span class="badge" style="background:rgba(88,101,242,0.15);color:#7289da;font-size:12px;font-weight:600;padding:3px 8px;">
            ${speedText}
          </span>
        </td>
        <td style="padding:12px 14px;">
          <span class="badge" style="background:rgba(235,69,158,0.15);color:#eb459e;font-size:12px;font-weight:600;padding:3px 8px;">
            ${escapeHtml(pitchText)}
          </span>
        </td>
        <td style="padding:12px 14px;">
          <span class="badge" style="background:rgba(241,196,15,0.15);color:#f1c40f;font-size:12px;font-weight:600;padding:3px 8px;">
            ${volumePercent}%
          </span>
        </td>
        <td style="padding:12px 14px;text-align:right;white-space:nowrap;">
          <button type="button" class="btn btn-secondary btn-sm" onclick="previewMemberVoiceDirect('${safeUid}')" title="この設定で試聴" style="padding:5px 9px;margin-right:4px;">
            🔊
          </button>
          <button type="button" class="btn btn-primary btn-sm" onclick="openMemberVoiceEditModal('${safeUid}')" title="設定を編集" style="padding:5px 11px;margin-right:4px;">
            ✏️ 編集
          </button>
          <button type="button" class="btn btn-danger btn-sm" onclick="confirmResetMemberVoice('${safeUid}')" title="設定をリセット" style="background:#ed4245;color:white;border:none;padding:5px 9px;">
            🗑️
          </button>
        </td>
      </tr>
    `;
  }).join("");
}

function getProviderBadgeColor(provider) {
  switch ((provider || "").toUpperCase()) {
    case "VOICEVOX": return "#008080";
    case "SHAREVOX": return "#2d8a4e";
    case "COEIROINK": return "#1a73e8";
    case "OPENJTALK": return "#8e44ad";
    case "AZURE": return "#0078d4";
    case "GOOGLE": return "#ea4335";
    case "EDGE": return "#008272";
    default: return "#5865f2";
  }
}

async function previewMemberVoiceDirect(userId) {
  const user = MEMBER_VOICES_DATA.find(u => u.user_id === userId);
  if (!user) return;
  const v = user.voice;
  try {
    const text = "こんにちは！超低遅延で自然な音声をお届けします。";
    const res = await fetch("/api/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        speaker_id: v.speaker_id,
        text: text,
        pitch: v.pitch || "0%",
        speed: v.speed || 1.0,
        volume: v.volume || 0.8
      })
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      showToast(err.error || "試聴の生成に失敗しました", "error");
      return;
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    memberEditAudio.src = url;
    memberEditAudio.volume = Math.min(1.0, (v.volume || 0.8));
    await memberEditAudio.play();
  } catch (e) {
    showToast("試聴再生中にエラーが発生しました", "error");
  }
}

function openMemberVoiceEditModal(userId) {
  const user = MEMBER_VOICES_DATA.find(u => u.user_id === userId);
  if (!user) return;

  const avatarImgEl = document.getElementById("member-edit-avatar-img");
  const avatarFallbackEl = document.getElementById("member-edit-avatar-fallback");
  const nameEl = document.getElementById("member-edit-name");
  const idEl = document.getElementById("member-edit-id");
  const userIdInput = document.getElementById("member-edit-user-id");
  const speakerSelect = document.getElementById("member-edit-speaker");
  const bracketsCheck = document.getElementById("member-edit-brackets");

  if (avatarImgEl && avatarFallbackEl) {
    if (user.avatar_url) {
      avatarImgEl.src = user.avatar_url;
      avatarImgEl.style.display = "block";
      avatarFallbackEl.style.display = "none";
    } else {
      avatarImgEl.src = "";
      avatarImgEl.style.display = "none";
      avatarFallbackEl.style.display = "flex";
    }
  }
  nameEl.textContent = `${user.display_name} (@${user.username})`;
  idEl.textContent = `ID: ${user.user_id}`;
  userIdInput.value = user.user_id;

  // 話者ドロップダウン生成
  speakerSelect.innerHTML = "";
  const grouped = {};
  availableVoices.forEach(spk => {
    const prov = spk.provider || "OTHER";
    if (!grouped[prov]) grouped[prov] = [];
    grouped[prov].push(spk);
  });

  Object.keys(grouped).forEach(prov => {
    const optgroup = document.createElement("optgroup");
    optgroup.label = `--- ${prov} ---`;
    grouped[prov].forEach(spk => {
      const opt = document.createElement("option");
      opt.value = spk.id;
      opt.textContent = `${spk.name} (${spk.id})`;
      optgroup.appendChild(opt);
    });
    speakerSelect.appendChild(optgroup);
  });

  speakerSelect.value = user.voice.speaker_id;

  // 速度
  const speed = user.voice.speed !== undefined ? user.voice.speed : 1.0;
  updateMemberEditSpeed(speed);

  // ピッチ
  let pitchVal = 0;
  if (user.voice.pitch) {
    const m = user.voice.pitch.match(/([+-]?\d+)/);
    if (m) pitchVal = parseInt(m[1], 10);
  }
  updateMemberEditPitch(pitchVal);

  // 音量
  const vol = user.voice.volume !== undefined ? user.voice.volume : 0.8;
  const volPercent = Math.round(vol * 100);
  updateMemberEditVolume(volPercent);

  // 括弧
  bracketsCheck.checked = user.voice.strip_name_brackets !== false;

  modal.style.display = "flex";
}

function closeMemberVoiceModal() {
  const modal = document.getElementById("member-voice-edit-modal");
  if (modal) modal.style.display = "none";
  if (memberEditAudio) memberEditAudio.pause();
}

function updateMemberEditSpeed(val) {
  const num = parseFloat(val);
  const input = document.getElementById("member-edit-speed");
  const badge = document.getElementById("member-edit-speed-val");
  if (input) input.value = num;
  if (badge) badge.textContent = `${num.toFixed(2)}x`;
}

function setMemberEditSpeed(val) {
  updateMemberEditSpeed(val);
}

function updateMemberEditPitch(val) {
  const num = parseInt(val, 10);
  const input = document.getElementById("member-edit-pitch");
  const badge = document.getElementById("member-edit-pitch-val");
  if (input) input.value = num;
  const sign = num > 0 ? "+" : "";
  if (badge) badge.textContent = `${sign}${num}%`;
}

function setMemberEditPitch(val) {
  updateMemberEditPitch(val);
}

function updateMemberEditVolume(val) {
  const num = parseInt(val, 10);
  const input = document.getElementById("member-edit-volume");
  const badge = document.getElementById("member-edit-volume-val");
  if (input) input.value = num;
  if (badge) badge.textContent = `${num}%`;
}

function setMemberEditVolume(val) {
  updateMemberEditVolume(val);
}

async function previewMemberVoiceInModal() {
  const speakerId = document.getElementById("member-edit-speaker").value;
  const speed = parseFloat(document.getElementById("member-edit-speed").value);
  const pitchNum = parseInt(document.getElementById("member-edit-pitch").value, 10);
  const pitch = `${pitchNum > 0 ? "+" : ""}${pitchNum}%`;
  const volumePercent = parseInt(document.getElementById("member-edit-volume").value, 10);
  const volume = volumePercent / 100.0;

  const btn = document.getElementById("member-edit-preview-btn");
  if (btn) btn.disabled = true;

  try {
    const text = "こんにちは！超低遅延で自然な音声をお届けします。";
    const res = await fetch("/api/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        speaker_id: speakerId,
        text: text,
        pitch: pitch,
        speed: speed,
        volume: volume
      })
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      showToast(err.error || "試聴の生成に失敗しました", "error");
      return;
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    memberEditAudio.src = url;
    memberEditAudio.volume = Math.min(1.0, volume);
    await memberEditAudio.play();
  } catch (e) {
    showToast("試聴再生中にエラーが発生しました", "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function saveMemberVoiceFromModal() {
  const userId = document.getElementById("member-edit-user-id").value;
  if (!userId) return;

  const speakerId = document.getElementById("member-edit-speaker").value;
  const speed = parseFloat(document.getElementById("member-edit-speed").value);
  const pitchNum = parseInt(document.getElementById("member-edit-pitch").value, 10);
  const pitch = `${pitchNum > 0 ? "+" : ""}${pitchNum}%`;
  const volumePercent = parseInt(document.getElementById("member-edit-volume").value, 10);
  const volume = volumePercent / 100.0;
  const stripBrackets = document.getElementById("member-edit-brackets").checked;

  const saveBtn = document.getElementById("member-edit-save-btn");
  if (saveBtn) saveBtn.disabled = true;

  try {
    const res = await fetch(`/api/admin/guild_users/${userId}?guild_id=${currentGuildId}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        speaker_id: speakerId,
        pitch: pitch,
        speed: speed,
        volume: volume,
        strip_name_brackets: stripBrackets
      })
    });

    if (res.ok) {
      showToast("メンバーの音声設定を保存しました！", "success");
      closeMemberVoiceModal();
      await loadMemberVoices(currentGuildId);
    } else {
      const err = await res.json().catch(() => ({}));
      showToast(err.error || "保存に失敗しました", "error");
    }
  } catch (e) {
    showToast("通信エラーが発生しました", "error");
  } finally {
    if (saveBtn) saveBtn.disabled = false;
  }
}

async function confirmResetMemberVoice(userId) {
  const user = MEMBER_VOICES_DATA.find(u => u && u.user_id === userId);
  const displayName = user ? (user.display_name || user.username || userId) : userId;
  if (!confirm(`「${displayName}」の個人設定をリセットしますか？\nリセットするとサーバーデフォルトまたは初期選定状態に戻ります。`)) {
    return;
  }
  await executeResetMemberVoice(userId);
}

async function deleteMemberVoiceFromModal() {
  const userId = document.getElementById("member-edit-user-id").value;
  if (!userId) return;
  if (!confirm("このメンバーの個人設定を削除（リセット）しますか？")) return;
  closeMemberVoiceModal();
  await executeResetMemberVoice(userId);
}

async function executeResetMemberVoice(userId) {
  try {
    const res = await fetch(`/api/admin/guild_users/${userId}?guild_id=${currentGuildId}`, {
      method: "DELETE"
    });
    if (res.ok) {
      showToast("個人設定をリセットしました", "success");
      await loadMemberVoices(currentGuildId);
    } else {
      const err = await res.json().catch(() => ({}));
      showToast(err.error || "リセットに失敗しました", "error");
    }
  } catch (e) {
    showToast("通信エラーが発生しました", "error");
  }
}

window.loadMemberVoices = loadMemberVoices;
window.onMemberVoiceSearchInput = onMemberVoiceSearchInput;
window.renderMemberVoicesTable = renderMemberVoicesTable;


// --- Webhook 読み上げ ---
let WEBHOOKS_DATA = [];

function _webhookFormatTime(value) {
  if (!value) return "未使用";
  const raw = String(value);
  const d = new Date(raw.includes("T") ? raw : raw.replace(" ", "T") + "Z");
  return isNaN(d.getTime()) ? raw : d.toLocaleString();
}

function _webhookFillSelects(selectedVc = "", selectedSpeaker = "") {
  const vcSel = document.getElementById("webhook-vc");
  const spSel = document.getElementById("webhook-speaker");
  if (vcSel) {
    const vcs = currentGuildChannels.voice || [];
    vcSel.innerHTML = vcs.length
      ? vcs.map(c => `<option value="${escapeHtml(String(c.id))}">🔊 ${escapeHtml(c.name)}</option>`).join("")
      : `<option value="">(ボイスチャンネルがありません)</option>`;
    if (selectedVc) vcSel.value = String(selectedVc);
  }
  if (spSel) {
    const opts = [`<option value="">サーバー既定の話者</option>`].concat(
      (availableVoices || []).map(v => `<option value="${escapeHtml(String(v.id))}">${escapeHtml(v.name || v.id)}</option>`)
    );
    spSel.innerHTML = opts.join("");
    spSel.value = selectedSpeaker || "";
  }
}

function _webhookRenderExamples(url, token) {
  const u = url || "https://<ダッシュボードのURL>/api/webhook/<webhook_id>";
  const t = token || "<トークン>";
  const curl = document.getElementById("webhook-example-curl");
  const py = document.getElementById("webhook-example-python");
  if (curl) {
    curl.textContent =
`curl -X POST '${u}' \\
  -H 'Authorization: Bearer ${t}' \\
  -H 'Content-Type: application/json' \\
  -d '{"text": "テストです", "priority": false}'`;
  }
  if (py) {
    py.textContent =
`import requests

res = requests.post(
    "${u}",
    headers={"Authorization": "Bearer ${t}"},
    json={"text": "テストです", "priority": False},
    timeout=10,
)
print(res.status_code, res.json())`;
  }
}

async function loadWebhooks(guildId = null) {
  const targetGid = guildId || currentGuildId;
  if (!targetGid) return;
  const tbody = document.getElementById("webhooks-table-body");
  if (tbody) {
    tbody.innerHTML = `<tr><td colspan="5" style="text-align:center;padding:24px;color:var(--text-muted);"><div class="loading-spinner"></div> 読み込み中...</td></tr>`;
  }
  if (!(currentGuildChannels.voice || []).length) {
    await loadGuildChannels(targetGid);
  }
  const editing = document.getElementById("webhook-edit-id");
  if (!editing || !editing.value) _webhookFillSelects();
  try {
    const res = await fetch(`/api/webhooks?guild_id=${encodeURIComponent(targetGid)}`);
    if (res.status === 403) {
      currentGuildPerms.has_role = false;
      currentGuildPerms.is_admin = false;
      updatePermissionsUI();
      return;
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      if (tbody) tbody.innerHTML = `<tr><td colspan="5" style="text-align:center;padding:24px;color:#ff4757;">⚠️ ${escapeHtml(data.error || "読み込みに失敗しました")}</td></tr>`;
      return;
    }
    WEBHOOKS_DATA = Array.isArray(data.webhooks) ? data.webhooks : [];
    if (data.limits) {
      const lt = document.getElementById("webhook-limit-text");
      const lr = document.getElementById("webhook-limit-rate");
      if (lt && data.limits.max_text) lt.textContent = data.limits.max_text;
      if (lr && data.limits.rate_per_minute) lr.textContent = data.limits.rate_per_minute;
    }
    renderWebhooksTable();
    const panel = document.getElementById("webhook-token-panel");
    if (!panel || panel.hidden) {
      _webhookRenderExamples(WEBHOOKS_DATA.length ? WEBHOOKS_DATA[0].url : "", "");
    }
  } catch (e) {
    console.error("Failed to load webhooks:", e);
    if (tbody) tbody.innerHTML = `<tr><td colspan="5" style="text-align:center;padding:24px;color:#ff4757;">⚠️ サーバーとの通信に失敗しました。</td></tr>`;
  }
}

function renderWebhooksTable() {
  const tbody = document.getElementById("webhooks-table-body");
  const badge = document.getElementById("webhooks-count-badge");
  if (badge) badge.textContent = `🔗 Webhook: ${WEBHOOKS_DATA.length}件`;
  if (!tbody) return;
  if (!WEBHOOKS_DATA.length) {
    tbody.innerHTML = `<tr><td colspan="5" style="text-align:center;padding:24px;color:var(--text-muted);">Webhook はまだありません。上のフォームから作成できます。</td></tr>`;
    return;
  }
  tbody.innerHTML = WEBHOOKS_DATA.map(h => {
    const id = escapeHtml(h.webhook_id);
    return `<tr>
      <td><div style="font-weight:600;">${escapeHtml(h.name || "(名前なし)")}</div><div style="font-size:11px;color:var(--text-muted);font-family:monospace;">${id}</div></td>
      <td>🔊 ${escapeHtml(h.voice_channel_name || "")}</td>
      <td>${escapeHtml(h.speaker_name || (h.speaker_id ? h.speaker_id : "サーバー既定"))}</td>
      <td style="font-size:12px;">${escapeHtml(_webhookFormatTime(h.last_used_at))}</td>
      <td style="text-align:right;white-space:nowrap;">
        <button type="button" class="btn btn-secondary btn-sm" onclick="editWebhook('${id}')">✏️ 編集</button>
        <button type="button" class="btn btn-secondary btn-sm" onclick="rotateWebhookToken('${id}')">🔑 トークン再発行</button>
        <button type="button" class="btn btn-danger btn-sm" onclick="deleteWebhook('${id}')">🗑️ 削除</button>
      </td>
    </tr>`;
  }).join("");
}

function _webhookShowToken(url, token) {
  const panel = document.getElementById("webhook-token-panel");
  const urlEl = document.getElementById("webhook-issued-url");
  const tokEl = document.getElementById("webhook-issued-token");
  if (urlEl) urlEl.textContent = url || "";
  if (tokEl) tokEl.textContent = token || "";
  if (panel) panel.hidden = false;
  _webhookRenderExamples(url, token);
}

function _webhookHideToken() {
  const panel = document.getElementById("webhook-token-panel");
  const tokEl = document.getElementById("webhook-issued-token");
  if (tokEl) tokEl.textContent = "";
  if (panel) panel.hidden = true;
}

async function submitWebhookForm() {
  if (!currentGuildId) return;
  const editId = (document.getElementById("webhook-edit-id") || {}).value || "";
  const payload = {
    guild_id: currentGuildId,
    name: (document.getElementById("webhook-name") || {}).value || "",
    voice_channel_id: (document.getElementById("webhook-vc") || {}).value || "",
    speaker_id: (document.getElementById("webhook-speaker") || {}).value || "",
  };
  if (!payload.voice_channel_id) {
    showToast("読み上げ先のボイスチャンネルを選択してください", "error");
    return;
  }
  const btn = document.getElementById("webhook-submit-btn");
  if (btn) btn.disabled = true;
  try {
    const res = await fetch(editId ? `/api/webhooks/${encodeURIComponent(editId)}` : "/api/webhooks", {
      method: editId ? "PUT" : "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast(data.error || "保存に失敗しました", "error");
      return;
    }
    if (editId) {
      showToast("Webhook を更新しました", "success");
      cancelWebhookEdit();
    } else {
      showToast("Webhook を作成しました。トークンを今すぐコピーしてください", "success");
      const nameEl = document.getElementById("webhook-name");
      if (nameEl) nameEl.value = "";
      _webhookShowToken(data.webhook && data.webhook.url, data.token);
    }
    await loadWebhooks(currentGuildId);
  } catch (e) {
    console.error("Failed to save webhook:", e);
    showToast("サーバーとの通信に失敗しました", "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

function editWebhook(webhookId) {
  const h = WEBHOOKS_DATA.find(x => x.webhook_id === webhookId);
  if (!h) return;
  _webhookHideToken();
  document.getElementById("webhook-edit-id").value = h.webhook_id;
  document.getElementById("webhook-name").value = h.name || "";
  _webhookFillSelects(h.voice_channel_id, h.speaker_id);
  document.getElementById("webhook-form-title").textContent = `✏️ Webhook を編集: ${h.name || h.webhook_id}`;
  document.getElementById("webhook-submit-btn").textContent = "💾 保存";
  document.getElementById("webhook-cancel-btn").style.display = "inline-block";
  document.getElementById("webhook-form-title").scrollIntoView({ behavior: "smooth", block: "center" });
}

function cancelWebhookEdit() {
  document.getElementById("webhook-edit-id").value = "";
  document.getElementById("webhook-name").value = "";
  document.getElementById("webhook-form-title").textContent = "➕ Webhook を作成";
  document.getElementById("webhook-submit-btn").textContent = "➕ 作成";
  document.getElementById("webhook-cancel-btn").style.display = "none";
  _webhookFillSelects();
}

async function deleteWebhook(webhookId) {
  const h = WEBHOOKS_DATA.find(x => x.webhook_id === webhookId);
  if (!confirm(`Webhook「${h ? (h.name || h.webhook_id) : webhookId}」を削除しますか？\nこの URL とトークンは使えなくなります。`)) return;
  try {
    const res = await fetch(`/api/webhooks/${encodeURIComponent(webhookId)}?guild_id=${encodeURIComponent(currentGuildId)}`, { method: "DELETE" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast(data.error || "削除に失敗しました", "error");
      return;
    }
    showToast("Webhook を削除しました", "success");
    const editing = document.getElementById("webhook-edit-id");
    if (editing && editing.value === webhookId) cancelWebhookEdit();
    _webhookHideToken();
    await loadWebhooks(currentGuildId);
  } catch (e) {
    console.error("Failed to delete webhook:", e);
    showToast("サーバーとの通信に失敗しました", "error");
  }
}

async function rotateWebhookToken(webhookId) {
  const h = WEBHOOKS_DATA.find(x => x.webhook_id === webhookId);
  if (!confirm(`Webhook「${h ? (h.name || h.webhook_id) : webhookId}」のトークンを再発行しますか？\n今のトークンはすぐに使えなくなります。`)) return;
  try {
    const res = await fetch(`/api/webhooks/${encodeURIComponent(webhookId)}/rotate`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ guild_id: currentGuildId }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast(data.error || "再発行に失敗しました", "error");
      return;
    }
    showToast("トークンを再発行しました。今すぐコピーしてください", "success");
    _webhookShowToken(h ? h.url : "", data.token);
    document.getElementById("webhook-token-panel").scrollIntoView({ behavior: "smooth", block: "center" });
  } catch (e) {
    console.error("Failed to rotate webhook token:", e);
    showToast("サーバーとの通信に失敗しました", "error");
  }
}

window.loadWebhooks = loadWebhooks;
window.renderWebhooksTable = renderWebhooksTable;
window.submitWebhookForm = submitWebhookForm;
window.editWebhook = editWebhook;
window.cancelWebhookEdit = cancelWebhookEdit;
window.deleteWebhook = deleteWebhook;
window.rotateWebhookToken = rotateWebhookToken;
window.openMemberVoiceEditModal = openMemberVoiceEditModal;
window.closeMemberVoiceModal = closeMemberVoiceModal;
window.updateMemberEditSpeed = updateMemberEditSpeed;
window.setMemberEditSpeed = setMemberEditSpeed;
window.updateMemberEditPitch = updateMemberEditPitch;
window.setMemberEditPitch = setMemberEditPitch;
window.updateMemberEditVolume = updateMemberEditVolume;
window.setMemberEditVolume = setMemberEditVolume;
window.previewMemberVoiceInModal = previewMemberVoiceInModal;
window.previewMemberVoiceDirect = previewMemberVoiceDirect;
window.saveMemberVoiceFromModal = saveMemberVoiceFromModal;
window.confirmResetMemberVoice = confirmResetMemberVoice;
window.deleteMemberVoiceFromModal = deleteMemberVoiceFromModal;

// --- 🚨 遅延・アンダーラン インシデント履歴 (原因調査用・DB永続化) ---

async function loadLatencyIncidents() {
  const tbody = document.getElementById("latency-incidents-tbody");
  const countBadge = document.getElementById("latency-incidents-count");
  if (!tbody) return;

  tbody.innerHTML = '<tr><td colspan="6" style="padding:16px;text-align:center;color:var(--text-muted);"><div class="loading-spinner"></div> インシデント履歴を読み込み中...</td></tr>';

  try {
    const res = await fetch("/api/system/latency/incidents?limit=50&include_queue_wait=false");
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const rawIncidents = Array.isArray(data.incidents) ? data.incidents : [];

    // 純粋なキュー滞留 (連投順番待ち・正常動作) を完全非表示
    const incidents = rawIncidents.filter(inc => {
      const types = inc.incident_types || [];
      const causes = inc.root_causes || [];
      if (types.length === 1 && types[0] === "F_QUEUE_WAIT") return false;
      if (causes.length === 1 && causes[0] === "QUEUE_CONGESTION" && !types.includes("A_UNDERRUN") && !types.includes("E_FALLBACK")) return false;
      return true;
    });

    if (countBadge) {
      countBadge.textContent = `${incidents.length}件`;
    }

    if (incidents.length === 0) {
      tbody.innerHTML = '<tr><td colspan="6" style="padding:16px;text-align:center;color:#2ecc71;">✨ 記録された遅延・音途切れインシデントはありません（全発話が健全に処理されています）</td></tr>';
      return;
    }

    tbody.innerHTML = incidents.map(inc => {
      const occ = inc.occurred_at ? inc.occurred_at.replace("T", " ").slice(5, 19) : "--";
      const rec = inc.record || {};
      const user = rec.user_name || "不明";
      const text = inc.full_text || rec.text || rec.text_preview || "";
      const ttfs = rec.turn_ttfs_ms !== undefined ? Math.round(rec.turn_ttfs_ms) : "--";
      const underrun = rec.underrun_ms !== undefined ? Math.round(rec.underrun_ms) : 0;

      // 種別バッジ
      const types = inc.incident_types || [];
      const typeBadges = types.map(t => {
        let label = t;
        let bg = "rgba(240,71,71,0.2)";
        let color = "#ff9b9b";
        if (t === "A_UNDERRUN") { label = "⚠️ 音途切れ"; bg = "rgba(240,71,71,0.3)"; color = "#ff6b6b"; }
        else if (t === "B_PREROLL_TIMEOUT") { label = "⏳ プリロール上限"; bg = "rgba(250,166,26,0.2)"; color = "#f1c40f"; }
        else if (t === "C_SLOW_FIRST_AUDIO") { label = "🐢 初動遅延"; bg = "rgba(250,166,26,0.2)"; color = "#f1c40f"; }
        else if (t === "D_RTF_OVER") { label = "📈 RTF超過"; bg = "rgba(235,69,158,0.2)"; color = "#eb459e"; }
        else if (t === "E_FALLBACK") { label = "☁️ クラウド切替"; bg = "rgba(88,101,242,0.2)"; color = "#7289da"; }
        else if (t === "F_QUEUE_WAIT") { label = "👥 キュー滞留"; bg = "rgba(149,165,166,0.2)"; color = "#95a5a6"; }
        return `<span class="badge" style="background:${bg};color:${color};font-size:10px;padding:2px 5px;margin-right:3px;">${escapeHtml(label)}</span>`;
      }).join("");

      // 原因バッジ
      const causes = inc.root_causes || [];
      const causeBadges = causes.map(c => {
        let label = c;
        let bg = "rgba(255,255,255,0.06)";
        let color = "var(--text-light)";
        if (c === "SPECULATIVE_FALLBACK") { label = "⚡ 投機フォールバック (ローカル遅延)"; color = "#50e6ff"; bg = "rgba(0,176,244,0.15)"; }
        else if (c === "VOICE_CLONE_FAILED") { label = "🎙️ ボイスクローンの合成失敗"; color = "#e67e22"; bg = "rgba(230,126,34,0.15)"; }
        else if (c === "QUEUE_CONGESTION") { label = "⏳ 連投順番待ち (正常)"; color = "var(--text-muted)"; }
        else if (c === "TEXT_SPLIT_OVERHEAD") { label = "📖 形態素・文分割遅延"; color = "#e67e22"; bg = "rgba(230,126,34,0.15)"; }
        else if (c.startsWith("CLOUD_API_LATENCY_CHUNK_")) { label = `☁️ クラウドAPI遅延 (#${c.split('_').pop()})`; color = "#3498db"; bg = "rgba(52,152,219,0.15)"; }
        else if (c === "SHORT_TEXT_RTF_SPIKE") { label = "⚡ 極短文RTFスパイク (正常)"; color = "var(--text-muted)"; bg = "rgba(255,255,255,0.06)"; }
        else if (c === "PREROLL_WAIT_DOMINANT") { label = "⏳ プリロール待機上限"; color = "#f1c40f"; bg = "rgba(241,196,15,0.15)"; }
        else if (c === "VOICE_PIPELINE_STALL") { label = "🔌 再生パイプライン待機"; color = "#e74c3c"; bg = "rgba(231,76,60,0.15)"; }
        else if (c === "DISCORD_GATEWAY_DELAY") { label = "🌐 Discord通信ラグ"; color = "#9b59b6"; bg = "rgba(155,89,182,0.15)"; }
        else if (c.startsWith("UNDERRUN_CHUNK_")) { label = `⚠️ 途切れ (#${c.split('_').pop()})`; color = "#ff6b6b"; }
        else if (c.startsWith("WORKER_SLOW_CHUNK_")) { label = `🐢 処理遅延 (#${c.split('_').pop()})`; color = "#f1c40f"; }
        else if (c.startsWith("COEIROINK_COLD_LOAD_")) { label = `❄️ モデル初読込 (#${c.split('_').pop()})`; color = "#00b0f4"; }
        else if (c === "UNCLASSIFIED") { label = "❓ 未分類"; color = "var(--text-dim)"; bg = "rgba(255,255,255,0.04)"; }
        return `<span class="badge" style="background:${bg};color:${color};font-size:10px;padding:2px 5px;margin-right:3px;">${escapeHtml(label)}</span>`;
      }).join("");

      const chunks = rec.chunks || [];
      let chunksDetailHtml = "";
      if (chunks.length > 0) {
        chunksDetailHtml = `
          <div style="margin-top:6px;padding:6px 8px;background:rgba(0,0,0,0.3);border-radius:4px;font-size:10px;">
            <div style="font-weight:600;color:var(--text-muted);margin-bottom:4px;">チャンク詳細:</div>
            ${chunks.map(ch => `
              <div style="display:flex;gap:8px;align-items:center;padding:2px 0;border-bottom:1px solid rgba(255,255,255,0.03);">
                <span style="color:var(--text-dim);width:24px;">#${ch.chunk_index}</span>
                <span style="color:var(--text-light);flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">"${escapeHtml(ch.text)}"</span>
                <span style="color:${ch.provider === 'edge' || ch.provider === 'azure' ? '#50e6ff' : '#a8ff78'};">${escapeHtml(ch.worker || ch.provider)}</span>
                <span style="font-family:monospace;color:var(--text-muted);">${ch.is_cached ? '⚡キャッシュ' : Math.round(ch.synth_ms || 0) + 'ms'}</span>
              </div>
            `).join("")}
          </div>
        `;
      }

      return `
        <tr style="border-bottom:1px solid rgba(255,255,255,0.04);transition:background 0.2s;" onmouseover="this.style.background='rgba(255,255,255,0.02)'" onmouseout="this.style.background='transparent'">
          <td style="padding:8px 8px;font-family:monospace;color:var(--text-muted);white-space:nowrap;">${occ}</td>
          <td style="padding:8px 8px;max-width:260px;">
            <div style="font-weight:600;color:var(--text-light);font-size:11px;">${escapeHtml(user)}</div>
            <div style="color:var(--text-muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:10px;" title="${escapeHtml(text)}">${escapeHtml(text)}</div>
            ${chunksDetailHtml}
          </td>
          <td style="padding:8px 8px;">${typeBadges || '--'}</td>
          <td style="padding:8px 8px;">${causeBadges || '--'}</td>
          <td style="padding:8px 8px;text-align:right;font-family:monospace;font-weight:600;color:${ttfs > 1500 ? '#f1c40f' : 'var(--text-light)'};">${ttfs} ms</td>
          <td style="padding:8px 8px;text-align:right;font-family:monospace;font-weight:600;color:${underrun > 0 ? '#ff6b6b' : 'var(--text-dim)'};">${underrun > 0 ? underrun + ' ms' : '0 ms'}</td>
        </tr>
      `;
    }).join("");
  } catch (e) {
    console.error("loadLatencyIncidents error:", e);
    tbody.innerHTML = `<tr><td colspan="6" style="padding:16px;text-align:center;color:#ff6b6b;">⚠️ インシデント履歴の取得に失敗しました: ${escapeHtml(e.message)}</td></tr>`;
  }
}

window.loadLatencyIncidents = loadLatencyIncidents;




// ==========================================
// 1. 管理者パスワードログイン処理
// ==========================================
async function handlePasswordLogin(event) {
  event.preventDefault();
  const pwdInput = document.getElementById("admin-login-pwd");
  const errDiv = document.getElementById("admin-login-err");
  const btn = document.getElementById("admin-login-btn");
  if (!pwdInput) return;

  const password = pwdInput.value.trim();
  if (!password) return;

  if (btn) btn.disabled = true;
  if (errDiv) errDiv.style.display = "none";

  try {
    const res = await fetch("/api/auth/login_password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: password })
    });
    const data = await res.json();
    if (res.ok && (data.success || data.status === "ok")) {
      showToast("管理者としてログインしました 🔑", "success");
      setTimeout(() => {
        window.location.reload();
      }, 500);
    } else {
      if (errDiv) {
        errDiv.textContent = `❌ ${data.error || "パスワードが正しくありません"}`;
        errDiv.style.display = "block";
      }
      showToast(data.error || "ログインに失敗しました", "error");
    }
  } catch (err) {
    if (errDiv) {
      errDiv.textContent = `❌ 通信エラー: ${err.message}`;
      errDiv.style.display = "block";
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ==========================================
// 【B案】Discordアプリ ワンタップ承認ログイン (番号確認付き)
// ==========================================
let appLoginPollTimer = null;
let appLoginCountdownTimer = null;

function initAppLoginUsername() {
  const input = document.getElementById("app-login-username");
  if (!input) return;
  try {
    const saved = localStorage.getItem("ttsbot_last_login_user");
    if (saved && !input.value) {
      input.value = saved;
    }
  } catch (e) {}
}

async function submitDiscordAppLogin() {
  const input = document.getElementById("app-login-username");
  const errDiv = document.getElementById("app-login-err");
  const btn = document.getElementById("app-login-submit-btn");
  if (!input) return;

  const username = input.value.trim();
  if (!username) {
    if (errDiv) {
      errDiv.textContent = "❌ ユーザー名またはIDを入力してください";
      errDiv.style.display = "block";
    }
    input.focus();
    return;
  }

  // localStorage に記憶
  try {
    localStorage.setItem("ttsbot_last_login_user", username);
  } catch (e) {}

  if (errDiv) errDiv.style.display = "none";
  if (btn) btn.disabled = true;

  try {
    const res = await fetch("/api/auth/discord_app_login/request", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username_or_id: username })
    });
    const data = await res.json();
    if (!res.ok || !data.success) {
      if (errDiv) {
        errDiv.textContent = `❌ ${data.error || "リクエスト送信に失敗しました"}`;
        errDiv.style.display = "block";
      }
      showToast(data.error || "リクエスト送信失敗", "error");
      if (btn) btn.disabled = false;
      return;
    }

    // 成功: 待機画面へ切り替え
    const formView = document.getElementById("app-login-form-view");
    const waitingView = document.getElementById("app-login-waiting-view");
    const badge = document.getElementById("app-login-verify-badge");
    if (formView) formView.style.display = "none";
    if (waitingView) waitingView.style.display = "block";
    if (badge) badge.textContent = data.verify_code || "--";

    showToast("Discord DMへ承認メッセージを送信しました 📲", "info");

    startAppLoginPolling(data.req_id, data.expires_in || 120);
  } catch (err) {
    if (errDiv) {
      errDiv.textContent = `❌ 通信エラー: ${err.message}`;
      errDiv.style.display = "block";
    }
    if (btn) btn.disabled = false;
  }
}
window.submitDiscordAppLogin = submitDiscordAppLogin;

function cancelDiscordAppLogin() {
  if (appLoginPollTimer) clearInterval(appLoginPollTimer);
  if (appLoginCountdownTimer) clearInterval(appLoginCountdownTimer);
  appLoginPollTimer = null;
  appLoginCountdownTimer = null;

  const formView = document.getElementById("app-login-form-view");
  const waitingView = document.getElementById("app-login-waiting-view");
  const btn = document.getElementById("app-login-submit-btn");
  if (waitingView) waitingView.style.display = "none";
  if (formView) formView.style.display = "block";
  if (btn) btn.disabled = false;
}
window.cancelDiscordAppLogin = cancelDiscordAppLogin;

function startAppLoginPolling(reqId, expiresInSec) {
  if (appLoginPollTimer) clearInterval(appLoginPollTimer);
  if (appLoginCountdownTimer) clearInterval(appLoginCountdownTimer);

  const formView = document.getElementById("app-login-form-view");
  const waitingView = document.getElementById("app-login-waiting-view");
  const timerSpan = document.getElementById("app-login-timer");
  if (formView) formView.style.display = "none";
  if (waitingView) waitingView.style.display = "block";

  let remaining = expiresInSec;
  if (timerSpan) timerSpan.textContent = `残り ${remaining} 秒`;

  appLoginCountdownTimer = setInterval(() => {
    remaining--;
    if (timerSpan) timerSpan.textContent = `残り ${remaining} 秒`;
    if (remaining <= 0) {
      clearInterval(appLoginCountdownTimer);
      clearInterval(appLoginPollTimer);
      showToast("承認リクエストの有効期限が切れました。再度お試しください。", "warning");
      cancelDiscordAppLogin();
    }
  }, 1000);

  appLoginPollTimer = setInterval(async () => {
    try {
      const res = await fetch(`/api/auth/discord_app_login/status?req_id=${encodeURIComponent(reqId)}`);
      const data = await res.json();
      if (data.status === "approved") {
        clearInterval(appLoginCountdownTimer);
        clearInterval(appLoginPollTimer);
        showToast("Discordでの承認を確認しました！ログイン中... 🚀", "success");
        setTimeout(() => {
          window.location.href = "/";
        }, 500);
      } else if (data.status === "rejected") {
        clearInterval(appLoginCountdownTimer);
        clearInterval(appLoginPollTimer);
        showToast("ログインリクエストが拒否されました ❌", "error");
        cancelDiscordAppLogin();
      } else if (data.status === "expired" || data.status === "not_found") {
        clearInterval(appLoginCountdownTimer);
        clearInterval(appLoginPollTimer);
        showToast("リクエストが期限切れとなりました", "warning");
        cancelDiscordAppLogin();
      }
    } catch (e) {
      console.warn("App login polling error:", e);
    }
  }, 1500);
}

// ==========================================
// Discord OAuth2 動的リダイレクト URI 表示＆コピー
// ==========================================
function initDynamicRedirectUri() {
  const codeEl = document.getElementById("dynamic-oauth-redirect-uri");
  if (!codeEl) return;
  const redirectUri = window.location.origin.replace(/\/$/, "") + "/callback";
  codeEl.textContent = redirectUri;
}

function copyDynamicRedirectUri() {
  const codeEl = document.getElementById("dynamic-oauth-redirect-uri");
  const text = codeEl ? codeEl.textContent.trim() : (window.location.origin.replace(/\/$/, "") + "/callback");
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(() => {
      showToast("リダイレクト URI をクリップボードにコピーしました 📋", "success");
    }).catch(() => {
      prompt("以下のリダイレクト URI をコピーしてください:", text);
    });
  } else {
    prompt("以下のリダイレクト URI をコピーしてください:", text);
  }
}
window.copyDynamicRedirectUri = copyDynamicRedirectUri;
window.initDynamicRedirectUri = initDynamicRedirectUri;

// ==========================================
// 1.5. Manager Node (HA Active-Standby) 管理 & Worker ノード統制
// ==========================================
function formatUptime(seconds) {
  const d = Math.floor(seconds / 86400);
  const h = Math.floor((seconds % 86400) / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = Math.floor(seconds % 60);
  if (d > 0) return `${d}日 ${h}時間 ${m}分`;
  if (h > 0) return `${h}時間 ${m}分 ${s}秒`;
  return `${m}分 ${s}秒`;
}

async function loadManagerNodes() {
  const grid = document.getElementById("manager-nodes-grid");
  const badge = document.getElementById("manager-nodes-badge");
  if (!grid) return;

  try {
    const res = await fetch("/api/system/manager_nodes");
    if (!res.ok) {
      const raw = await res.text();
      let err = {};
      try { err = JSON.parse(raw); } catch(_) {}
      grid.innerHTML = `<div style="grid-column:1/-1;padding:24px;text-align:center;color:#ff6b6b;">⚠️ Manager Node情報の取得に失敗しました: ${escapeHtml(err.error || res.statusText || raw.slice(0, 80))}</div>`;
      return;
    }
    const data = await res.json();
    const master = data.master || {};
    const slaves = data.slaves || [];

    if (badge) {
      const activeSlaves = slaves.filter(s => s.status === "online").length;
      const targetBadge = activeSlaves >= 2 ? "🟢 冗長化 完了 (推奨2台達成)" : (activeSlaves === 1 ? "🟡 最小冗長化 (1台待機中 / 推奨2台)" : "⚪ 待機ノードなし (推奨2台)");
      badge.textContent = `主系 1台 / 待機 ${activeSlaves}台 [${targetBadge}]`;
      badge.style.background = activeSlaves >= 2 ? "#3ba55c" : (activeSlaves === 1 ? "#faa81a" : "var(--primary, #5865f2)");
    }

    // 現在のオリジンURLを案内ボックスに反映
    const currentOrigin = window.location.origin;
    document.querySelectorAll(".current-origin-url").forEach(el => {
      el.textContent = currentOrigin;
    });

    let cardsHtml = "";

    // 1. Master カード
    const masterUptime = master.uptime_seconds != null ? formatUptime(master.uptime_seconds) : "-";
    const masterContainerId = (master.container_hostname && master.container_hostname !== master.hostname) ? `<span style="font-size:11px;color:var(--text-dim);font-family:monospace;font-weight:normal;" title="Container ID">(${escapeHtml(master.container_hostname)})</span>` : "";
    const masterLocalIpDisplay = master.local_ip ? `${escapeHtml(master.local_ip)} <span style="font-size:10px;color:var(--text-dim);">(Host: ${escapeHtml(master.ip || '-')})</span>` : escapeHtml(master.ip || "-");
    const masterOwner = (master.owner_name || "ホスト管理者").trim();
    const masterOwnerUid = master.owner_user_id || 0;
    const canEditManager = Boolean(window.APP_USER_DATA && window.APP_USER_DATA.is_admin);
    const masterOwnerBadge = `<span class="worker-owner-badge" title="所有者 Discord ID: ${escapeHtml(masterOwnerUid || '-')}" ${canEditManager ? `onclick="promptEditManagerNodeOwner('master_primary', '${escapeHtml(masterOwner)}', event)" style="cursor:pointer;background:rgba(80,230,255,0.12);border:1px solid rgba(80,230,255,0.35);color:#50e6ff;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:600;"` : 'style="background:rgba(80,230,255,0.12);border:1px solid rgba(80,230,255,0.35);color:#50e6ff;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:600;"'}>👤 ${escapeHtml(masterOwner)}${canEditManager ? ' ✏️' : ''}</span>`;

    cardsHtml += `
      <div class="card" style="background:rgba(88,101,242,0.08);border:1px solid rgba(88,101,242,0.35);padding:16px;border-radius:10px;position:relative;">
        <div style="display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:10px;">
          <div>
            <div style="font-size:12px;color:#7289da;font-weight:700;display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              <span>👑 主系ノード (Primary Master)</span>
              <span class="badge" style="background:rgba(88,101,242,0.25);color:#7289da;border:1px solid rgba(88,101,242,0.5);font-weight:700;">★ Priority 0 (最優先本尊)</span>
              ${masterOwnerBadge}
            </div>
            <h4 style="margin:4px 0 0;font-size:16px;color:var(--text-normal);display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <span>${escapeHtml(master.hostname || "Master Node")}</span>
              ${masterContainerId}
            </h4>
          </div>
          <span class="badge" style="background:rgba(46,204,113,0.2);color:#2ecc71;border:1px solid rgba(46,204,113,0.4);font-weight:700;">🟢 Active (稼働中)</span>
        </div>

        <div style="font-size:12px;color:var(--text-muted);display:grid;grid-template-columns:1fr 1fr;gap:6px;background:rgba(0,0,0,0.2);padding:10px;border-radius:6px;margin-bottom:12px;">
          <div>所有者: <strong style="color:#50e6ff;">${escapeHtml(masterOwner)} <span style="font-size:10px;color:var(--text-dim);font-weight:normal;">(${masterOwnerUid})</span></strong></div>
          <div>IP: <strong style="color:var(--text-normal);">${masterLocalIpDisplay}</strong></div>
          <div>OS: <strong style="color:var(--text-normal);">${escapeHtml(master.os_name || "Linux")}</strong></div>
          <div>Docker: <strong style="color:var(--text-normal);">${master.docker_version && master.docker_version !== 'N/A' ? 'v' + escapeHtml(master.docker_version) : 'N/A'}</strong></div>
          <div>Version: <strong style="color:var(--text-normal);">v${escapeHtml(master.version || "-")}</strong></div>
          <div>Python: <strong style="color:var(--text-normal);">${escapeHtml(master.python_version || "-")}</strong></div>
          <div>稼働Bot数: <strong style="color:#50e6ff;">${master.active_bots || 1}台</strong></div>
          <div>稼働時間: <strong style="color:var(--text-normal);">${masterUptime}</strong></div>
        </div>

        <div style="font-size:11px;color:var(--text-dim);display:flex;align-items:center;gap:6px;">
          <span>⚡</span>
          <span>Discord VC接続・WebUI・SQLite DB書き込みを担当する主系ノードです。</span>
        </div>
      </div>
    `;

    // 2. Slave カード群
    if (slaves.length === 0) {
      cardsHtml += `
        <div class="card" style="padding:20px;background:rgba(0,0,0,0.15);border:1px dashed rgba(255,255,255,0.12);border-radius:10px;display:flex;flex-direction:column;justify-content:center;align-items:center;text-align:center;">
          <div style="font-size:28px;margin-bottom:8px;">🛡️</div>
          <div style="font-weight:600;font-size:14px;color:var(--text-muted);">Standby (Slave) ノード未登録 (推奨: 2台)</div>
          <div style="font-size:12px;color:var(--text-dim);margin-top:4px;max-width:340px;">
            副系サーバーを用意し、下のワンライナーを実行することで無停止フェイルオーバー対応のHAクラスタ（推奨2台待機構成）を組むことができます。
          </div>
        </div>
      `;
    } else {
      slaves.forEach(slave => {
        let statusBadge = "";
        let borderCol = "rgba(255,255,255,0.08)";
        if (slave.status === "online") {
          statusBadge = `<span class="badge" style="background:rgba(46,204,113,0.2);color:#2ecc71;border:1px solid rgba(46,204,113,0.4);font-weight:700;">🟢 Standby (待機中)</span>`;
          borderCol = "rgba(46,204,113,0.3)";
        } else if (slave.status === "revoked") {
          statusBadge = `<span class="badge" style="background:rgba(231,76,60,0.15);color:#ff6b6b;border:1px solid rgba(231,76,60,0.3);font-weight:700;">🛑 停止・除外済</span>`;
          borderCol = "rgba(231,76,60,0.25)";
        } else {
          statusBadge = `<span class="badge" style="background:rgba(241,196,15,0.2);color:#f1c40f;border:1px solid rgba(241,196,15,0.4);font-weight:700;">⚪ 切断 (${slave.last_seen_ago >= 0 ? slave.last_seen_ago + '秒前' : '未交信'})</span>`;
          borderCol = "rgba(241,196,15,0.25)";
        }

        const prio = slave.priority || 1;
        const failoverLabel = prio === 1 ? '最速昇格 約90秒' : (prio === 2 ? '待機昇格 約3分' : (prio === 3 ? '待機昇格 約5分' : `待機昇格 約${5 + (prio - 3) * 2}分`));
        const priorityBadge = `
          <span class="badge" style="background:${prio === 1 ? 'rgba(88,101,242,0.25)' : 'rgba(155,89,182,0.25)'};color:${prio === 1 ? '#7289da' : '#bb86fc'};border:1px solid ${prio === 1 ? 'rgba(88,101,242,0.5)' : 'rgba(155,89,182,0.5)'};font-weight:700;">
            ★ Priority ${prio} (${failoverLabel})
          </span>
        `;

        // ローカル直通検証状態バッジ
        let directBadge = "";
        let slaveIpDisplay = "";
        if (slave.is_direct_verified && slave.local_ip) {
          directBadge = `<span class="badge" style="background:rgba(46,204,113,0.15);color:#2ecc71;border:1px solid rgba(46,204,113,0.35);font-size:10px;" title="MasterのローカルIPに対するHandshake照合に成功し、LAN直接接続されています">🟢 LAN直通検証済</span>`;
          slaveIpDisplay = `<strong style="color:#2ecc71;">${escapeHtml(slave.local_ip)}</strong> <span style="font-size:10px;color:var(--text-dim);">(WAN: ${escapeHtml(slave.ip || '-')})</span>`;
        } else {
          directBadge = `<span class="badge" style="background:rgba(88,101,242,0.15);color:#7289da;border:1px solid rgba(88,101,242,0.35);font-size:10px;" title="外部WAN/Cloudflare経由で安全に通信しています">🌐 WAN経由通信</span>`;
          slaveIpDisplay = `<strong style="color:var(--text-normal);">${escapeHtml(slave.ip || "-")}</strong>` + (slave.local_ip ? ` <span style="font-size:10px;color:var(--text-dim);">(LAN: ${escapeHtml(slave.local_ip)})</span>` : '');
        }

        const slaveContainerId = (slave.container_hostname && slave.container_hostname !== slave.hostname) ? `<span style="font-size:11px;color:var(--text-dim);font-family:monospace;font-weight:normal;" title="Container ID">(${escapeHtml(slave.container_hostname)})</span>` : "";

        const lastSyncText = slave.last_sync_ago >= 0 ? `${slave.last_sync_ago}秒前` : (slave.last_sync > 0 ? new Date(slave.last_sync * 1000).toLocaleTimeString() : "未同期");
        const lastSeenText = slave.last_seen_ago >= 0 ? `${slave.last_seen_ago}秒前` : (slave.last_seen > 0 ? new Date(slave.last_seen * 1000).toLocaleTimeString() : "未交信");

        let actionBtnHtml = "";
        const updateBtn = `
          <button class="btn btn-sm" onclick="triggerStandbyUpdate('${escapeHtml(slave.node_id)}', this)" style="background:rgba(88,101,242,0.15);border:1px solid rgba(88,101,242,0.4);color:#50e6ff;cursor:pointer;font-weight:600;padding:4px 10px;border-radius:6px;transition:all 0.2s;margin-right:6px;" title="このStandbyノードにMasterの最新コードを即時同期・自律アップデートさせます">
            🔄 Standbyを更新
          </button>
        `;
        const cacheSyncBtn = `
          <button class="btn btn-sm" onclick="triggerStandbyCacheSync('${escapeHtml(slave.node_id)}', this)" style="background:rgba(46,204,113,0.15);border:1px solid rgba(46,204,113,0.4);color:#2ecc71;cursor:pointer;font-weight:600;padding:4px 10px;border-radius:6px;transition:all 0.2s;margin-right:6px;" title="このStandbyノードに頻出音声キャッシュ (hit>=2) を即時同期させます">
            📦 キャッシュ同期
          </button>
        `;
        if (slave.status !== "revoked") {
          actionBtnHtml = `
            ${updateBtn}
            ${cacheSyncBtn}
            <button class="btn btn-sm" onclick="revokeManagerSlave('${escapeHtml(slave.node_id)}')" style="background:rgba(231,76,60,0.15);border:1px solid rgba(231,76,60,0.4);color:#ff6b6b;cursor:pointer;font-weight:600;padding:4px 10px;border-radius:6px;transition:all 0.2s;" title="このSlaveノードを除外・停止します。次回アクセス時に410 Goneが送られ安全停止します。">
              🛑 登録解除 & 停止 (Revoke)
            </button>
          `;
        } else {
          actionBtnHtml = `
            <button class="btn btn-sm" onclick="deleteManagerSlave('${escapeHtml(slave.node_id)}')" style="background:rgba(255,255,255,0.08);border:1px solid rgba(255,255,255,0.15);color:var(--text-muted);cursor:pointer;padding:4px 10px;border-radius:6px;" title="登録履歴から完全に削除します">
              🗑️ 履歴から削除
            </button>
          `;
        }

        const dockerText = slave.docker_version && slave.docker_version !== 'N/A' ? ` (v${escapeHtml(slave.docker_version)})` : '';
        const osText = escapeHtml(slave.os_name || "Linux") + dockerText;

        const slaveOwner = (slave.owner_name || "未設定").trim();
        const slaveOwnerUid = slave.owner_user_id || 0;
        const slaveOwnerBadge = `<span class="worker-owner-badge" title="所有者 Discord ID: ${escapeHtml(slaveOwnerUid || '-')}" ${canEditManager ? `onclick="promptEditManagerNodeOwner('${escapeHtml(slave.node_id)}', '${escapeHtml(slaveOwner)}', event)" style="cursor:pointer;background:rgba(80,230,255,0.12);border:1px solid rgba(80,230,255,0.35);color:#50e6ff;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:600;"` : 'style="background:rgba(80,230,255,0.12);border:1px solid rgba(80,230,255,0.35);color:#50e6ff;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:600;"'}>👤 ${escapeHtml(slaveOwner)}${canEditManager ? ' ✏️' : ''}</span>`;

        cardsHtml += `
          <div class="card" style="background:rgba(0,0,0,0.2);border:1px solid ${borderCol};padding:16px;border-radius:10px;">
            <div style="display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:10px;flex-wrap:wrap;gap:8px;">
              <div>
                <div style="font-size:12px;color:var(--text-muted);font-weight:700;display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                  <span>🛡️ 待機ノード (Standby Slave)</span>
                  ${priorityBadge}
                  ${directBadge}
                  ${slaveOwnerBadge}
                </div>
                <h4 style="margin:4px 0 0;font-size:15px;color:var(--text-normal);display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                  <span>${escapeHtml(slave.hostname || "Slave Node")}</span>
                  ${slaveContainerId}
                </h4>
                <div style="font-size:11px;color:var(--text-dim);font-family:monospace;margin-top:2px;">
                  ID: ${escapeHtml(slave.node_id)}
                </div>
              </div>
              ${statusBadge}
            </div>

            <div style="font-size:12px;color:var(--text-muted);display:grid;grid-template-columns:1fr 1fr;gap:6px;background:rgba(0,0,0,0.25);padding:10px;border-radius:6px;margin-bottom:12px;">
              <div>所有者: <strong style="color:#50e6ff;">${escapeHtml(slaveOwner)} <span style="font-size:10px;color:var(--text-dim);font-weight:normal;">(${slaveOwnerUid})</span></strong></div>
              <div>IP: ${slaveIpDisplay}</div>
              <div>OS / Docker: <strong style="color:var(--text-normal);">${osText}</strong></div>
              <div>スペック: <strong style="color:var(--text-normal);">${escapeHtml(slave.spec_display || "-")}</strong></div>
              <div>Python: <strong style="color:${slave.runtime_outdated ? '#f1c40f' : 'var(--text-normal)'};">${escapeHtml(slave.python_version || "不明")}</strong>${slave.runtime_outdated ? ` <span title="Master とイメージ (Python 本体・ライブラリ) が異なります。待機中に自動で最新イメージへ更新されます。${slave.image_update_status ? ' 状態: ' + escapeHtml(slave.image_update_status) : ''}" style="font-size:10px;color:#f1c40f;">⏳ イメージ更新待ち${slave.image_update_status ? ' (' + escapeHtml(slave.image_update_status) + ')' : ''}</span>` : ''}</div>
              <div>最終ハートビート: <strong style="color:var(--text-normal);">${lastSeenText}</strong></div>
              <div>最終DB同期: <strong style="color:#50e6ff;">${lastSyncText}</strong></div>
            </div>

            <div style="display:flex;justify-content:space-between;align-items:center;padding-top:8px;border-top:1px solid rgba(255,255,255,0.06);flex-wrap:wrap;gap:8px;">
              <div style="display:flex;align-items:center;gap:6px;font-size:12px;">
                <span style="color:var(--text-muted);">昇格優先度:</span>
                <select onchange="setManagerSlavePriority('${escapeHtml(slave.node_id)}', parseInt(this.value, 10))" style="background:#2b2d31;color:#fff;border:1px solid rgba(255,255,255,0.2);padding:3px 8px;border-radius:4px;font-size:12px;cursor:pointer;">
                  <option value="1" ${prio === 1 ? 'selected' : ''}>Priority 1 (約90秒 最速昇格)</option>
                  <option value="2" ${prio === 2 ? 'selected' : ''}>Priority 2 (約3分 待機昇格)</option>
                  <option value="3" ${prio === 3 ? 'selected' : ''}>Priority 3 (約5分 待機昇格)</option>
                  <option value="4" ${prio === 4 ? 'selected' : ''}>Priority 4 (約7分 待機昇格)</option>
                  <option value="5" ${prio === 5 ? 'selected' : ''}>Priority 5 (約9分 待機昇格)</option>
                </select>
              </div>
              <div>${actionBtnHtml}</div>
            </div>
          </div>
        `;
      });
    }

    grid.innerHTML = cardsHtml;
  } catch (err) {
    console.error("loadManagerNodes error:", err);
    grid.innerHTML = `<div style="grid-column:1/-1;padding:24px;text-align:center;color:#ff6b6b;">⚠️ Manager Node情報の取得中にエラーが発生しました: ${escapeHtml(err.message)}</div>`;
  }
}

async function promptEditManagerNodeOwner(nodeId, currentOwner, event) {
  if (event) {
    event.stopPropagation();
    event.preventDefault();
  }
  const cleanCurrent = (currentOwner || "").trim();
  const nodeLabel = nodeId === "master_primary" ? "👑 主系ノード (Primary Master)" : `🛡️ 待機ノード「${nodeId}」`;
  const input = prompt(`${nodeLabel} の所有者名を入力してください:\n(空欄にしてOKを押すと未設定に戻せます)`, cleanCurrent);
  if (input === null) return; // キャンセル

  const newOwner = input.trim();
  try {
    const resp = await fetch("/api/system/manager_nodes/owner", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ node_id: nodeId, owner_name: newOwner })
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);

    showToast(data.message || `所有者を「${newOwner || '未設定'}」に設定しました 👤`, "success");

    if (typeof loadManagerNodes === "function") {
      loadManagerNodes();
    }
  } catch (e) {
    showToast(`所有者の更新に失敗しました: ${e.message}`, "error");
  }
}
window.promptEditManagerNodeOwner = promptEditManagerNodeOwner;

async function setManagerSlavePriority(nodeId, priority) {
  try {
    const res = await fetch("/api/system/manager_nodes/priority", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ node_id: nodeId, priority: priority })
    });
    const data = await res.json();
    if (res.ok && data.status === "ok") {
      loadManagerNodes();
    } else {
      alert("優先度の変更に失敗しました: " + (data.error || res.statusText));
    }
  } catch (err) {
    alert("通信エラー: " + err.message);
  }
}
window.setManagerSlavePriority = setManagerSlavePriority;

async function autoSortManagerPriorityBySpec() {
  if (!confirm("接続されている待機 (Slave) ノードの RAM 容量・CPU コア数を自動判定し、ハイスペック順に Priority 1, 2... を割り当てますか？")) {
    return;
  }
  try {
    const res = await fetch("/api/system/manager_nodes/priority", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "auto_spec" })
    });
    const data = await res.json();
    if (res.ok && data.status === "ok") {
      alert(data.message || "スペック順に優先度を再割り当てしました。");
      loadManagerNodes();
    } else {
      alert("スペック整列に失敗しました: " + (data.error || res.statusText));
    }
  } catch (err) {
    alert("通信エラー: " + err.message);
  }
}
window.autoSortManagerPriorityBySpec = autoSortManagerPriorityBySpec;

async function revokeManagerSlave(nodeId) {
  if (!confirm(`⚠️ Manager Slave [${nodeId}] を除外・自律停止しますか？\n\n次回アクセス時に自律停止指令 (HTTP 410 Gone) が送出され、誤昇格（スプリットブレイン）を起こすことなく安全にプロセスが停止します。`)) {
    return;
  }
  try {
    const res = await fetch("/api/system/manager_nodes/revoke", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ node_id: nodeId })
    });
    const data = await res.json();
    if (res.ok && data.status === "ok") {
      alert(data.message || "Slaveを除外・停止対象に登録しました。");
      loadManagerNodes();
    } else {
      alert("除外・停止に失敗しました: " + (data.error || res.statusText));
    }
  } catch (err) {
    alert("通信エラー: " + err.message);
  }
}
window.revokeManagerSlave = revokeManagerSlave;

async function deleteManagerSlave(nodeId) {
  if (!confirm(`Manager Slave [${nodeId}] の登録履歴を完全に削除しますか？`)) {
    return;
  }
  try {
    const res = await fetch(`/api/system/manager_nodes/${encodeURIComponent(nodeId)}`, {
      method: "DELETE"
    });
    const data = await res.json();
    if (res.ok && data.status === "ok") {
      alert(data.message || "登録履歴を削除しました。");
      loadManagerNodes();
    } else {
      alert("削除に失敗しました: " + (data.error || res.statusText));
    }
  } catch (err) {
    alert("通信エラー: " + err.message);
  }
}
window.deleteManagerSlave = deleteManagerSlave;

async function triggerStandbyUpdate(nodeId, btn) {
  if (!confirm(`Standbyノード [${nodeId}] に最新コードの同期と自律アップデートを指示しますか？\n（次のハートビート時に安全に自律更新・再起動されます）`)) return;
  const originalText = btn ? btn.textContent : "";
  if (btn) { btn.disabled = true; btn.textContent = "⏳ 指示送信中..."; }
  try {
    const res = await fetch("/api/ha/broadcast_update", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ node_id: nodeId })
    });
    const data = await res.json();
    if (res.ok) {
      if (typeof showToast === "function") {
        showToast(`Standby [${nodeId}] に更新シグナルを送信しました`, "success");
      } else {
        alert(`Standby [${nodeId}] に更新シグナルを送信しました`);
      }
    } else {
      alert(`更新指示エラー: ${data.error || res.statusText}`);
    }
  } catch (err) {
    alert(`通信エラー: ${err.message}`);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = originalText; }
    loadManagerNodes();
  }
}
window.triggerStandbyUpdate = triggerStandbyUpdate;

async function triggerAllStandbysUpdate(btn) {
  if (!confirm("すべてのStandby Slaveノードに最新コードの同期と自律アップデートを一括指示しますか？")) return;
  const originalText = btn ? btn.textContent : "";
  if (btn) { btn.disabled = true; btn.textContent = "⏳ 一括送信中..."; }
  try {
    const res = await fetch("/api/ha/broadcast_update", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({})
    });
    const data = await res.json();
    if (res.ok) {
      if (typeof showToast === "function") {
        showToast("全Standbyノードに更新シグナルを一括送信しました", "success");
      } else {
        alert("全Standbyノードに更新シグナルを一括送信しました");
      }
    } else {
      alert(`一括更新エラー: ${data.error || res.statusText}`);
    }
  } catch (err) {
    alert(`通信エラー: ${err.message}`);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = originalText; }
    loadManagerNodes();
  }
}
window.triggerAllStandbysUpdate = triggerAllStandbysUpdate;

async function triggerStandbyCacheSync(nodeId, btn) {
  const targetLabel = nodeId ? `Standbyノード [${nodeId}]` : "すべてのStandbyノード";
  if (!confirm(`${targetLabel} に再利用実績のある音声キャッシュ (hit>=2) を即時同期させますか？`)) return;
  const originalText = btn ? btn.textContent : "";
  if (btn) { btn.disabled = true; btn.textContent = "⏳ 同期指示中..."; }
  try {
    const res = await fetch("/api/system/manager_nodes/cache_sync", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(nodeId ? { node_id: nodeId } : {})
    });
    let data;
    try {
      data = await res.json();
    } catch {
      const text = await res.text().catch(() => "");
      throw new Error(`HTTP ${res.status}: ${text.slice(0, 80) || res.statusText}`);
    }
    if (res.ok) {
      if (typeof showToast === "function") {
        showToast(data.message || `${targetLabel} にキャッシュ同期シグナルを送信しました`, "success");
      } else {
        alert(data.message || `${targetLabel} にキャッシュ同期シグナルを送信しました`);
      }
    } else {
      alert(`キャッシュ同期指示エラー: ${data.error || res.statusText}`);
    }
  } catch (err) {
    alert(`通信エラー: ${err.message}`);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = originalText; }
    loadManagerNodes();
  }
}
window.triggerStandbyCacheSync = triggerStandbyCacheSync;

// --- 🎯 投機的キャッシュ事前生成 (ホットワードプレウォーム) ---
async function loadSpeculativeCacheStatus() {
  try {
    const res = await fetch("/api/system/cache/speculative_status");
    if (!res.ok) return;
    const data = await res.json();

    const statusBadge = document.getElementById("spec-status-badge");
    if (statusBadge) {
      if (data.is_running) {
        statusBadge.textContent = "⚡ 事前生成実行中...";
        statusBadge.style.background = "#eb459e";
      } else {
        statusBadge.textContent = "待機中 (アイドル)";
        statusBadge.style.background = "#23a55a";
      }
    }

    const lastRunText = document.getElementById("spec-last-run-text");
    if (lastRunText) {
      if (data.last_run_time) {
        const d = new Date(data.last_run_time * 1000);
        lastRunText.textContent = `${d.getFullYear()}/${(d.getMonth()+1).toString().padStart(2, '0')}/${d.getDate().toString().padStart(2, '0')} ${d.getHours().toString().padStart(2, '0')}:${d.getMinutes().toString().padStart(2, '0')}:${d.getSeconds().toString().padStart(2, '0')}`;
      } else {
        lastRunText.textContent = "未実行";
      }
    }

    const statsText = document.getElementById("spec-last-stats-text");
    if (statsText && data.last_stats) {
      const s = data.last_stats;
      if (s.status === "completed") {
        statsText.textContent = `(生成: ${s.generated}件, 既存スキップ: ${s.skipped}件, 所要時間: ${s.duration_seconds}s)`;
      } else if (s.status === "no_candidates") {
        statsText.textContent = "(対象候補なし)";
      }
    }

    // 🎯 頻出ホットワード候補（歴代定番 TOP 30 vs 直近急上昇 TOP 30 ハイブリッド）の描画
    const hybrid = data.candidates_hybrid || {};
    const alltimeList = Array.isArray(hybrid.alltime) ? hybrid.alltime : [];
    const recentList = Array.isArray(hybrid.recent) ? hybrid.recent : [];
    const combinedList = Array.isArray(hybrid.combined) ? hybrid.combined : (Array.isArray(data.candidates_top20) ? data.candidates_top20 : []);

    const totalBadge = document.getElementById("spec-total-badge");
    if (totalBadge) {
      totalBadge.textContent = `合計 ${combinedList.length} 件 (生成対象)`;
    }

    // 1. 🏆 歴代定番枠 (TOP 30)
    const alltimeCountElem = document.getElementById("spec-alltime-count");
    const alltimeListElem = document.getElementById("spec-alltime-candidates-list");
    if (alltimeCountElem) alltimeCountElem.textContent = `${alltimeList.length} 件`;
    if (alltimeListElem) {
      if (alltimeList.length === 0) {
        alltimeListElem.innerHTML = '<span style="font-size:11px;color:var(--text-muted);padding:4px;">直近3日間に利用実績がある定番フレーズはありません。</span>';
      } else {
        alltimeListElem.innerHTML = alltimeList.map(c => `
          <div style="background:rgba(192,132,252,0.08);border:1px solid rgba(192,132,252,0.25);padding:3px 8px;border-radius:5px;font-size:11px;display:flex;align-items:center;gap:5px;">
            <span style="font-weight:600;color:var(--text-main);">${escapeHtml(c.text)}</span>
            <span style="background:rgba(192,132,252,0.3);color:#e9d5ff;font-size:9px;padding:1px 4px;border-radius:3px;font-weight:bold;">${Number(c.total_hits || 0).toLocaleString()} hits</span>
          </div>
        `).join("");
      }
    }

    // 2. 🔥 直近急上昇枠 (TOP 30)
    const recentCountElem = document.getElementById("spec-recent-count");
    const recentListElem = document.getElementById("spec-recent-candidates-list");
    if (recentCountElem) recentCountElem.textContent = `${recentList.length} 件`;
    if (recentListElem) {
      if (recentList.length === 0) {
        recentListElem.innerHTML = '<span style="font-size:11px;color:var(--text-muted);padding:4px;">直近3日間に新規作成・3回以上利用された急上昇フレーズはありません。</span>';
      } else {
        recentListElem.innerHTML = recentList.map(c => `
          <div style="background:rgba(245,158,11,0.08);border:1px solid rgba(245,158,11,0.25);padding:3px 8px;border-radius:5px;font-size:11px;display:flex;align-items:center;gap:5px;">
            <span style="font-weight:600;color:var(--text-main);">${escapeHtml(c.text)}</span>
            <span style="background:rgba(245,158,11,0.3);color:#fde68a;font-size:9px;padding:1px 4px;border-radius:3px;font-weight:bold;">${Number(c.total_hits || 0).toLocaleString()} hits</span>
          </div>
        `).join("");
      }
    }

    // レガシー互換要素へのフォールバック
    const countElem = document.getElementById("spec-candidate-count");
    const listElem = document.getElementById("spec-candidates-list");
    if (countElem) countElem.textContent = `${combinedList.length} 件検出`;
    if (listElem && !alltimeListElem) {
      if (combinedList.length === 0) {
        listElem.innerHTML = '<span style="font-size:12px;color:var(--text-muted);">直近3日間で3回以上再利用された候補フレーズは現在ありません。</span>';
      } else {
        listElem.innerHTML = combinedList.map(c => `
          <div style="background:rgba(255,255,255,0.06);border:1px solid rgba(255,255,255,0.1);padding:4px 10px;border-radius:6px;font-size:12px;display:flex;align-items:center;gap:6px;">
            <span style="font-weight:600;color:var(--text-main);">${escapeHtml(c.text)}</span>
            <span style="background:rgba(88,101,242,0.25);color:#5865f2;font-size:10px;padding:1px 5px;border-radius:4px;font-weight:bold;">${Number(c.total_hits || 0).toLocaleString()} hits</span>
          </div>
        `).join("");
      }
    }

    // 🎙️ 対象音声モデル一覧（クラウド・ローカル動的集約）の描画
    const speakersCountElem = document.getElementById("spec-speakers-count-text");
    const speakersSummaryElem = document.getElementById("spec-speakers-summary-text");
    const speakersListElem = document.getElementById("spec-speakers-list");
    if (speakersListElem) {
      const speakers = data.target_speakers || [];
      if (speakersCountElem) speakersCountElem.textContent = `${speakers.length} 種`;
      if (speakersSummaryElem) speakersSummaryElem.textContent = `全${speakers.length}種 自動追従中`;

      if (speakers.length === 0) {
        speakersListElem.innerHTML = '<span style="font-size:12px;color:var(--text-muted);">設定中モデルなし</span>';
      } else {
        speakersListElem.innerHTML = speakers.map(spk => {
          const spkId = typeof spk === "object" ? (spk.id || "") : String(spk);
          const spkName = typeof spk === "object" ? (spk.name || spkId) : spkId;
          const spkProv = typeof spk === "object" ? (spk.provider || "") : "";

          let badgeStyle = "background:rgba(255,255,255,0.08);color:var(--text-muted);border:1px solid rgba(255,255,255,0.15);";
          let provLabel = "Azure";

          if (spkProv === "voicevox" || spkId.startsWith("vv_")) {
            badgeStyle = "background:rgba(35, 165, 90, 0.2);color:#57f287;border:1px solid rgba(35, 165, 90, 0.4);";
            provLabel = "VOICEVOX";
          } else if (spkProv === "coeiroink" || spkId.startsWith("ci_")) {
            badgeStyle = "background:rgba(235, 69, 158, 0.2);color:#f47fff;border:1px solid rgba(235, 69, 158, 0.4);";
            provLabel = "COEIROINK";
          } else if (spkProv === "sharevox" || spkId.startsWith("sv_")) {
            badgeStyle = "background:rgba(245, 158, 11, 0.2);color:#fbbf24;border:1px solid rgba(245, 158, 11, 0.4);";
            provLabel = "SHAREVOX";
          } else if (spkProv === "google" || spkId.startsWith("g_")) {
            badgeStyle = "background:rgba(66, 133, 244, 0.2);color:#8ab4f8;border:1px solid rgba(66, 133, 244, 0.4);";
            provLabel = "Google";
          } else {
            badgeStyle = "background:rgba(168, 85, 247, 0.2);color:#c084fc;border:1px solid rgba(168, 85, 247, 0.4);";
            provLabel = "Azure/Edge";
          }

          return `
            <span style="${badgeStyle}padding:2px 8px;border-radius:4px;font-size:11px;display:inline-flex;align-items:center;gap:4px;" title="${provLabel}: ${escapeHtml(spkName)} (${escapeHtml(spkId)})">
              <span style="font-size:9px;opacity:0.8;text-transform:uppercase;font-weight:600;">${provLabel}</span>
              <strong style="color:var(--text-main);">${escapeHtml(spkName)}</strong>
            </span>
          `;
        }).join("");
      }
    }
  } catch (err) {
    console.debug("Error loading speculative cache status:", err);
  }
}
window.loadSpeculativeCacheStatus = loadSpeculativeCacheStatus;

async function triggerSpeculativePrewarm(btn) {
  if (!confirm("直近3日間の頻出単語（3回以上再利用）をバックグラウンドで先行生成しますか？\\n※生成完了後、Standbyノードへのキャッシュ同期も自動連動します。")) return;
  const originalText = btn ? btn.textContent : "";
  if (btn) { btn.disabled = true; btn.textContent = "⏳ 開始中..."; }

  try {
    const res = await fetch("/api/system/cache/speculative_trigger", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ days: 3, min_hits: 3, sync_standby: true })
    });
    let data;
    try {
      data = await res.json();
    } catch {
      const text = await res.text().catch(() => "");
      throw new Error(`HTTP ${res.status}: ${text.slice(0, 80) || res.statusText}`);
    }
    if (res.ok) {
      if (typeof showToast === "function") {
        showToast(data.message, "success");
      } else {
        alert(data.message);
      }
    } else {
      alert(`事前生成開始エラー: ${data.error || data.message || res.statusText}`);
    }
  } catch (err) {
    alert(`通信エラー: ${err.message}`);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = originalText; }
    loadSpeculativeCacheStatus();
  }
}
window.triggerSpeculativePrewarm = triggerSpeculativePrewarm;

async function loadWorkerNodes() {
  try {
    const res = await fetch("/api/worker/nodes");
    if (!res.ok) return;
    const data = await res.json();
    if (data.pools) {
      renderWorkerNodes(data.pools);
    }
  } catch (err) {
    console.error("loadWorkerNodes error:", err);
  }
}
window.loadWorkerNodes = loadWorkerNodes;

let workerNodesPollTimer = null;

function startWorkerNodesPolling() {
  if (workerNodesPollTimer) clearInterval(workerNodesPollTimer);
  refreshVisibleNodes();
  // 「Bot・冗長化」「Worker・負荷分散」の表示中かつフォアグラウンド時のみ、5秒間隔で更新
  workerNodesPollTimer = setInterval(() => {
    if (!document.hidden) refreshVisibleNodes();
  }, 5000);
}

function refreshVisibleNodes() {
  if (isSubtabVisible("workers")) loadWorkerNodes();
  if (isSubtabVisible("bots")) loadManagerNodes();
}

function stopWorkerNodesPolling() {
  if (workerNodesPollTimer) {
    clearInterval(workerNodesPollTimer);
    workerNodesPollTimer = null;
  }
}

async function refreshWorkerNodes(btn) {
  const icon = document.getElementById("btn-refresh-workers-icon") || (btn ? btn.querySelector("span") : null);
  if (icon) {
    icon.style.display = "inline-block";
    icon.style.transition = "transform 0.6s ease";
    icon.style.transform = "rotate(360deg)";
  }
  if (btn) btn.disabled = true;
  try {
    await Promise.all([
      loadWorkerNodes(),
      typeof loadManagerNodes === "function" ? loadManagerNodes() : Promise.resolve()
    ]);
  } finally {
    setTimeout(() => {
      if (icon) icon.style.transform = "rotate(0deg)";
      if (btn) btn.disabled = false;
    }, 400);
  }
}
window.startWorkerNodesPolling = startWorkerNodesPolling;
window.stopWorkerNodesPolling = stopWorkerNodesPolling;
window.refreshWorkerNodes = refreshWorkerNodes;

async function kickWorkerNode(nodeId, ip, btn) {
  if (!confirm(`Workerノード [${nodeId || ip}] を切断・キックしますか？\nボランティア接続の場合はWebSocketが即座にクローズされます。`)) {
    return;
  }
  if (btn) btn.disabled = true;
  try {
    const res = await fetch("/api/worker/kick", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ node_id: nodeId, ip: ip })
    });
    const data = await res.json();
    if (res.ok && data.status === "ok") {
      alert(data.message || "Workerノードを切断しました。");
      loadWorkerNodes();
    } else {
      alert("切断に失敗しました: " + (data.error || res.statusText));
    }
  } catch (err) {
    alert("通信エラー: " + err.message);
  } finally {
    if (btn) btn.disabled = false;
  }
}
window.kickWorkerNode = kickWorkerNode;

// ==========================================
// 2. Discord Bot プール管理 (1〜10号機)
// ==========================================
async function loadBotSlots() {
  const grid = document.getElementById("bot-slots-grid");
  const badge = document.getElementById("bots-summary-badge");
  if (!grid) return;

  try {
    const res = await fetch("/api/system/bots");
    if (!res.ok) {
      const raw = await res.text();
      let err = {};
      try { err = JSON.parse(raw); } catch(_) {}
      grid.innerHTML = `<div style="grid-column:1/-1;padding:24px;text-align:center;color:#ff6b6b;">⚠️ Bot情報の取得に失敗しました: ${escapeHtml(err.error || res.statusText || raw.slice(0, 80))}</div>`;
      return;
    }
    const data = await res.json();
    const slots = data.slots || data.bots || [];

    if (badge) {
      const runningCnt = data.running_count !== undefined ? data.running_count : slots.filter(s => s.is_running || s.is_ready).length;
      const enabledCnt = data.enabled_count !== undefined ? data.enabled_count : slots.filter(s => s.is_enabled).length;
      const totalSlots = data.total_slots || slots.length || 10;
      badge.textContent = `稼働中: ${runningCnt} / ${enabledCnt} 台 (全${totalSlots}スロット)`;
      badge.style.background = runningCnt > 0 ? "var(--primary, #5865f2)" : "rgba(255,255,255,0.15)";
    }

    grid.innerHTML = slots.map(slot => {
      const idx = slot.index !== undefined ? slot.index : slot.bot_index;
      const isConfigured = slot.is_configured !== undefined ? slot.is_configured : Boolean(slot.is_registered);
      const isRunning = Boolean(slot.is_running);
      const isEnabled = Boolean(slot.is_enabled);
      const isPrimary = idx === 1;
      const tokenMasked = slot.token_masked || slot.masked_token || 'トークン未設定';
      const guildsCount = slot.guilds_count !== undefined ? slot.guilds_count : (slot.guild_count || 0);

      let statusBadge = "";
      let borderColor = "rgba(255,255,255,0.08)";
      if (!isConfigured) {
        statusBadge = `<span class="badge" style="background:rgba(255,255,255,0.06);color:var(--text-dim, #72767d);">未登録</span>`;
      } else if (isRunning) {
        statusBadge = `<span class="badge" style="background:rgba(46,204,113,0.2);color:#2ecc71;border:1px solid rgba(46,204,113,0.4);">🟢 接続中 (${Math.round(slot.ping_ms || 0)}ms)</span>`;
        borderColor = "rgba(46,204,113,0.3)";
      } else if (isEnabled) {
        statusBadge = `<span class="badge" style="background:rgba(241,196,15,0.2);color:#f1c40f;border:1px solid rgba(241,196,15,0.4);">🟡 接続準備中...</span>`;
        borderColor = "rgba(241,196,15,0.3)";
      } else {
        statusBadge = `<span class="badge" style="background:rgba(231,76,60,0.15);color:#ff6b6b;border:1px solid rgba(231,76,60,0.3);">⚪ 停止中</span>`;
      }

      const roleBadge = isPrimary
        ? `<span class="badge" style="background:rgba(88,101,242,0.25);color:#7289da;border:1px solid rgba(88,101,242,0.4);">👑 代表Bot / WebUI</span>`
        : `<span class="badge" style="background:rgba(255,255,255,0.06);color:var(--text-muted, #999);">⚡ 多重化ワーカー</span>`;

      let guildsListHtml = "";
      if (slot.guilds && slot.guilds.length > 0) {
        guildsListHtml = `
          <div style="margin-top:8px;padding-top:8px;border-top:1px solid rgba(255,255,255,0.05);font-size:11px;color:var(--text-muted);">
            参加サーバー (${guildsCount}件):
            <div style="margin-top:4px;display:flex;flex-wrap:wrap;gap:4px;">
              ${slot.guilds.map(g => `<span style="background:rgba(0,0,0,0.3);padding:2px 6px;border-radius:4px;color:var(--text-light);">${escapeHtml(g.name)}</span>`).join("")}
            </div>
          </div>
        `;
      }

      return `
        <div class="card" style="margin:0;padding:16px;background:rgba(0,0,0,0.2);border:1px solid ${borderColor};border-radius:8px;display:flex;flex-direction:column;justify-content:space-between;">
          <div>
            <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;margin-bottom:8px;">
              <div>
                <div style="font-weight:700;font-size:14px;color:var(--text-light);display:flex;align-items:center;gap:6px;">
                  <span>${idx}号機</span>
                  ${roleBadge}
                </div>
                <div style="font-size:12px;color:var(--text-muted);margin-top:2px;">
                  ${slot.label ? escapeHtml(slot.label) : '<span style="color:var(--text-dim);font-style:italic;">ラベルなし</span>'}
                </div>
              </div>
              <div>${statusBadge}</div>
            </div>

            <div style="font-size:11px;font-family:monospace;color:var(--text-dim);background:rgba(0,0,0,0.25);padding:4px 8px;border-radius:4px;margin:8px 0;word-break:break-all;">
              ${tokenMasked}
            </div>

            ${guildsListHtml}
          </div>

          <div style="display:flex;justify-content:space-between;align-items:center;margin-top:14px;padding-top:10px;border-top:1px solid rgba(255,255,255,0.08);">
            <div>
              ${isConfigured ? `
                <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;font-size:12px;color:var(--text-light);">
                  <input type="checkbox" ${isEnabled ? 'checked' : ''} onchange="toggleBotSlot(${idx}, this.checked)">
                  <span>${isEnabled ? '有効' : '無効'}</span>
                </label>
              ` : `
                <span style="font-size:12px;color:var(--text-dim);">未設定</span>
              `}
            </div>
            <div style="display:flex;gap:6px;">
              <button type="button" class="btn btn-secondary btn-sm" onclick="openAddBotModal(${idx}, '${escapeHtml(slot.label || '')}')" style="padding:4px 8px;font-size:11px;">
                ${isConfigured ? '編集' : '＋ 設定'}
              </button>
              ${isConfigured ? `
                <button type="button" class="btn btn-danger btn-sm" onclick="deleteBotSlot(${idx})" style="padding:4px 8px;font-size:11px;" title="トークンを削除">
                  🗑️
                </button>
              ` : ''}
            </div>
          </div>
        </div>
      `;
    }).join("");
  } catch (err) {
    console.error("loadBotSlots error:", err);
    grid.innerHTML = `<div style="grid-column:1/-1;padding:24px;text-align:center;color:#ff6b6b;">⚠️ Bot情報の取得中にエラーが発生しました: ${escapeHtml(err.message)}</div>`;
  }
}
window.loadBotSlots = loadBotSlots;

function openAddBotModal(idx = 1, label = "") {
  const modal = document.getElementById("bot-token-modal");
  const idxSelect = document.getElementById("bot-modal-index");
  const labelInput = document.getElementById("bot-modal-label");
  const tokenInput = document.getElementById("bot-modal-token");
  const enabledInput = document.getElementById("bot-modal-enabled");
  const title = document.getElementById("bot-modal-title");

  if (!modal) return;
  if (idxSelect) idxSelect.value = String(idx);
  if (labelInput) labelInput.value = label;
  if (tokenInput) tokenInput.value = "";
  if (enabledInput) enabledInput.checked = true;
  if (title) title.textContent = `Botトークンの設定 (${idx}号機)`;

  modal.style.display = "flex";
}
window.openAddBotModal = openAddBotModal;

function closeBotModal() {
  const modal = document.getElementById("bot-token-modal");
  if (modal) modal.style.display = "none";
}
window.closeBotModal = closeBotModal;

async function submitBotTokenForm(event) {
  event.preventDefault();
  const idx = parseInt(document.getElementById("bot-modal-index").value, 10);
  const label = document.getElementById("bot-modal-label").value.trim();
  const token = document.getElementById("bot-modal-token").value.trim();
  const enabled = document.getElementById("bot-modal-enabled").checked;
  const submitBtn = document.getElementById("bot-modal-submit-btn");

  if (!token) {
    showToast("Discord Bot Token を入力してください", "error");
    return;
  }

  if (submitBtn) submitBtn.disabled = true;

  try {
    const res = await fetch("/api/system/bots", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        bot_index: idx,
        token: token,
        label: label,
        is_enabled: enabled
      })
    });
    const rawText = await res.text();
    let data = {};
    try {
      data = JSON.parse(rawText);
    } catch (_) {
      showToast(`サーバーエラー (${res.status}): ${rawText.slice(0, 100)}`, "error");
      return;
    }

    if (res.ok && (data.status === "ok" || data.success)) {
      showToast(`${idx}号機トークンを設定しました 🚀`, "success");
      closeBotModal();
      loadBotSlots();
    } else {
      showToast(data.error || "Bot設定の保存に失敗しました", "error");
    }
  } catch (err) {
    showToast(`通信エラー: ${err.message}`, "error");
  } finally {
    if (submitBtn) submitBtn.disabled = false;
  }
}
window.submitBotTokenForm = submitBotTokenForm;

async function toggleBotSlot(idx, enabled) {
  try {
    const res = await fetch(`/api/system/bots/${idx}/toggle`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ is_enabled: enabled })
    });
    const rawText = await res.text();
    let data = {};
    try {
      data = JSON.parse(rawText);
    } catch (_) {
      showToast(`サーバーエラー (${res.status}): ${rawText.slice(0, 100)}`, "error");
      return;
    }

    if (res.ok && (data.status === "ok" || data.success)) {
      showToast(enabled ? `${idx}号機の起動を開始しました` : `${idx}号機を停止しました`, "success");
      loadBotSlots();
    } else {
      showToast(data.error || "状態変更に失敗しました", "error");
      loadBotSlots();
    }
  } catch (err) {
    showToast(`通信エラー: ${err.message}`, "error");
    loadBotSlots();
  }
}
window.toggleBotSlot = toggleBotSlot;

async function deleteBotSlot(idx) {
  if (!confirm(`${idx}号機の登録トークンを削除し、Botを切断・停止しますか？`)) {
    return;
  }
  try {
    const res = await fetch(`/api/system/bots/${idx}`, {
      method: "DELETE"
    });
    const rawText = await res.text();
    let data = {};
    try {
      data = JSON.parse(rawText);
    } catch (_) {
      showToast(`サーバーエラー (${res.status}): ${rawText.slice(0, 100)}`, "error");
      return;
    }

    if (res.ok && (data.status === "ok" || data.success)) {
      showToast(`${idx}号機を削除しました 🗑️`, "success");
      loadBotSlots();
    } else {
      showToast(data.error || "削除に失敗しました", "error");
    }
  } catch (err) {
    showToast(`通信エラー: ${err.message}`, "error");
  }
}
window.deleteBotSlot = deleteBotSlot;

function generateBotInviteLink() {
  const input = document.getElementById("invite-client-id-input");
  if (!input) return;
  const clientId = input.value.trim();
  if (!clientId) {
    showToast("Application Client ID を入力してください", "error");
    input.focus();
    return;
  }
  const url = `https://discord.com/api/oauth2/authorize?client_id=${encodeURIComponent(clientId)}&permissions=3148800&scope=bot%20applications.commands`;
  window.open(url, "_blank");
}
window.generateBotInviteLink = generateBotInviteLink;

// ==========================================
// 3. API・クレデンシャル設定 & Worker連携
// ==========================================
function updateWorkerOneliner(webBaseUrl, secret) {
  const pre = document.getElementById("worker-oneliner-code");
  if (!pre) return;

  const baseUrl = (webBaseUrl || window.location.origin).replace(/\/$/, "");
  let wsUrl = baseUrl.replace(/^http:/, "ws:").replace(/^https:/, "wss:");
  if (!wsUrl.includes("/api/worker/ws")) {
    wsUrl = `${wsUrl}/api/worker/ws`;
  }
  const sec = secret || "your_worker_secret_here";
  const cmd = `curl -sSL "${baseUrl}/setup-worker.sh" | bash -s -- --master-ws "${wsUrl}" --secret "${sec}"`;
  pre.textContent = cmd;
}

// --- ノードセットアップ用トークン (管理者用所有者安全紐づけ) ---
window.CURRENT_SETUP_TOKENS = null;
async function ensureSetupTokens() {
  if (window.CURRENT_SETUP_TOKENS) return window.CURRENT_SETUP_TOKENS;
  if (!window.APP_USER_DATA || !window.APP_USER_DATA.is_admin) return null;
  try {
    const res = await fetch("/api/admin/setup_tokens");
    if (res.ok) {
      const data = await res.json();
      if (data.status === "ok") {
        window.CURRENT_SETUP_TOKENS = data;
        return data;
      }
    }
  } catch (e) {
    console.warn("Failed to fetch setup tokens:", e);
  }
  return null;
}

// 秘密情報は公開配信スクリプトに埋め込まれないため、管理者が取得したクレデンシャルまたは個人SetupTokenをワンライナーに明示的に含める
async function updateStandbyOneliner(haSecret) {
  const shPre = document.getElementById("standby-oneliner-sh");
  const ps1Pre = document.getElementById("standby-oneliner-ps1");
  if (!shPre && !ps1Pre) return;

  const origin = window.location.origin.replace(/\/$/, "");
  let sec = haSecret || window.currentHaSecret || "<HA_SECRET>";
  const tokens = await ensureSetupTokens();
  if (tokens && tokens.standby_token) {
    sec = tokens.standby_token;
  }

  const shCmd = `curl -sSL "${origin}/setup-standby.sh" | sudo bash -s -- "" "${sec}"`;
  const ps1Cmd = `$env:TTSBOT_HA_SECRET="${sec}"; irm "${origin}/setup-standby.ps1" | iex`;

  if (shPre) shPre.textContent = shCmd;
  if (ps1Pre) ps1Pre.textContent = ps1Cmd;
}

async function updateClusterWorkerOneliner(workerSecret) {
  const shBox = document.getElementById("cluster-worker-setup-sh");
  const ps1Box = document.getElementById("cluster-worker-setup-ps1");
  if (!shBox && !ps1Box) return;

  const origin = window.location.origin.replace(/\/$/, "");
  let sec = workerSecret || window.currentWorkerSecret || window.VOLUNTEER_WORKER_TOKEN || "<WORKER_SECRET>";
  const tokens = await ensureSetupTokens();
  if (tokens && tokens.worker_token) {
    sec = tokens.worker_token;
  }

  const shCmd = `curl -sSL "${origin}/setup-worker.sh" | sudo bash -s -- --secret "${sec}"`;
  const ps1Cmd = `$env:TTSBOT_WORKER_SECRET="${sec}"; irm "${origin}/setup-worker.ps1" | iex`;

  if (shBox) shBox.textContent = shCmd;
  if (ps1Box) ps1Box.textContent = ps1Cmd;
}
window.updateClusterWorkerOneliner = updateClusterWorkerOneliner;
window.updateStandbyOneliner = updateStandbyOneliner;

function updateVolunteerOneliner() {
  const ps1Pre = document.getElementById("volunteer-ps1-code");
  const shPre = document.getElementById("volunteer-sh-code");
  if (!ps1Pre && !shPre) return;

  const origin = window.location.origin.replace(/\/$/, "");
  let wsUrl = origin.replace(/^http:/, "ws:").replace(/^https:/, "wss:");
  if (!wsUrl.includes("/api/worker/ws")) {
    wsUrl = `${wsUrl}/api/worker/ws`;
  }

  // ボランティアは個人トークンでのみ参加させる (端末とアカウントを紐づけ、ワーカー一覧に所有者を表示するため)
  const token = window.VOLUNTEER_PERSONAL_TOKEN || "";
  if (!token) {
    const hint = "（上の「参加用ワンライナーを発行」を押すと、ここにあなた専用のコマンドが表示されます）";
    if (ps1Pre) ps1Pre.textContent = hint;
    if (shPre) shPre.textContent = hint;
    return;
  }
  if (ps1Pre) {
    ps1Pre.textContent = `$env:TTSBOT_SERVER_URL="${wsUrl}"; $env:TTSBOT_WORKER_TOKEN="${token}"; irm "${origin}/volunteer/run_volunteer_gui.ps1" | iex`;
  }
  if (shPre) {
    shPre.textContent = `curl -sSL "${origin}/volunteer/run_volunteer.sh" | bash -s -- "${wsUrl}" "${token}"`;
  }
}

// --- ボランティアの個人トークン (発行・一覧・失効) ---
async function issueVolunteerToken(btn) {
  const labelInput = document.getElementById("volunteer-token-label");
  const label = labelInput ? labelInput.value.trim() : "";
  const orig = btn ? btn.innerHTML : "";
  if (btn) { btn.disabled = true; btn.innerHTML = "⏳ 発行中..."; }
  try {
    const resp = await fetch("/api/volunteer/tokens", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ label })
    });
    if (resp.status === 401) {
      showToast("ログインすると参加用トークンを発行できます", "error");
      return;
    }
    const data = await resp.json();
    if (!resp.ok || !data.token) throw new Error(data.message || `HTTP ${resp.status}`);
    window.VOLUNTEER_PERSONAL_TOKEN = data.token;
    updateVolunteerOneliner();
    const notice = document.getElementById("volunteer-token-issued");
    if (notice) notice.hidden = false;
    showToast("あなた専用の参加用ワンライナーを発行しました 🔑", "success");
    loadVolunteerTokens();
  } catch (e) {
    showToast(`トークンの発行に失敗しました: ${e.message}`, "error");
  } finally {
    if (btn) { btn.disabled = false; btn.innerHTML = orig; }
  }
}
window.issueVolunteerToken = issueVolunteerToken;

async function loadVolunteerTokens() {
  const box = document.getElementById("volunteer-my-tokens");
  const hint = document.getElementById("volunteer-token-login-hint");
  const form = document.getElementById("volunteer-token-form");
  if (!box) return;
  if (!window.APP_IS_LOGGED_IN) {
    if (hint) hint.hidden = false;
    if (form) form.hidden = true;
    box.innerHTML = "";
    return;
  }
  if (hint) hint.hidden = true;
  if (form) form.hidden = false;
  try {
    const resp = await fetch("/api/volunteer/tokens");
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    const tokens = data.tokens || [];
    const devices = data.devices || [];
    if (tokens.length === 0) {
      box.innerHTML = '<div style="font-size:12px;color:var(--text-dim);">発行済みのトークンはまだありません。</div>';
      return;
    }
    const rows = tokens.map(t => {
      const devs = devices.filter(d => d.token_id === t.token_id);
      const devHtml = devs.length
        ? devs.map(d => `<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:3px;">
            <span style="white-space:nowrap;">${d.online ? "🟢" : "⚪"} ${escapeHtml(d.device_name || d.node_id)}</span>
            <span style="font-size:11px;color:var(--text-dim);">💤 ${idlePolicyControlHtml(d.node_id)}</span>
          </div>`).join("")
        : '<span style="color:var(--text-dim);">未接続</span>';
      const revoked = Boolean(t.revoked_at);
      const action = revoked
        ? '<span style="color:var(--text-dim);">失効済み</span>'
        : `<button type="button" class="btn btn-secondary btn-sm" onclick="revokeVolunteerToken('${escapeHtml(t.token_id)}', this)" style="padding:2px 8px;font-size:11px;color:#ff6b6b;border-color:rgba(231,76,60,0.4);">失効</button>`;
      return `<tr style="${revoked ? "opacity:0.55;" : ""}">
        <td style="padding:6px 8px;">${escapeHtml(t.label || "(名称なし)")}</td>
        <td style="padding:6px 8px;font-size:11px;color:var(--text-dim);">${escapeHtml(t.created_at || "")}</td>
        <td style="padding:6px 8px;font-size:11px;color:var(--text-dim);">${escapeHtml(t.last_used_at || "-")}</td>
        <td style="padding:6px 8px;font-size:12px;">${devHtml}</td>
        <td style="padding:6px 8px;text-align:right;">${action}</td>
      </tr>`;
    }).join("");
    box.innerHTML = `<div style="overflow-x:auto;"><table style="width:100%;border-collapse:collapse;font-size:12px;">
      <thead><tr style="color:var(--text-muted);text-align:left;border-bottom:1px solid var(--border-color);">
        <th style="padding:6px 8px;">名前</th><th style="padding:6px 8px;">発行日時</th><th style="padding:6px 8px;">最終利用</th><th style="padding:6px 8px;">端末 / エンジン自動停止 (Docker モード)</th><th></th>
      </tr></thead><tbody>${rows}</tbody></table></div>`;
    applyNodeSettingsToControls(true);
  } catch (e) {
    box.innerHTML = `<div style="font-size:12px;color:#ff7878;">一覧の取得に失敗しました: ${escapeHtml(e.message)}</div>`;
  }
}
window.loadVolunteerTokens = loadVolunteerTokens;

async function revokeVolunteerToken(tokenId, btn) {
  if (!confirm("このトークンを失効させますか？\nこのトークンで接続中の端末は切断され、再接続できなくなります。")) return;
  if (btn) btn.disabled = true;
  try {
    const resp = await fetch(`/api/volunteer/tokens/${encodeURIComponent(tokenId)}`, { method: "DELETE" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    showToast("トークンを失効させました", "success");
    loadVolunteerTokens();
  } catch (e) {
    showToast(`失効に失敗しました: ${e.message}`, "error");
    if (btn) btn.disabled = false;
  }
}
window.revokeVolunteerToken = revokeVolunteerToken;
window.updateVolunteerOneliner = updateVolunteerOneliner;

async function loadCredentials() {
  const azureBadge = document.getElementById("azure-status-badge");
  const googleBadge = document.getElementById("google-status-badge");
  const azureRegionInput = document.getElementById("cred-azure-region");
  const workerSecretInput = document.getElementById("cred-worker-secret");
  const webBaseUrlInput = document.getElementById("cred-web-base-url");

  // Cloudflare Tunnel
  const tunnelBadge = document.getElementById("tunnel-status-badge");
  const tunnelInput = document.getElementById("cred-cloudflare-tunnel-token");
  const tunnelTokenState = document.getElementById("tunnel-token-state");
  const btnRestartTunnel = document.getElementById("btn-restart-tunnel");
  const btnStopTunnel = document.getElementById("btn-stop-tunnel");
  const btnClearToken = document.getElementById("btn-clear-tunnel-token");
  const tunnelRuntimeInfo = document.getElementById("tunnel-runtime-info");
  const tunnelStateText = document.getElementById("tunnel-container-state-text");
  const tunnelIdSpan = document.getElementById("tunnel-container-id-span");
  const tunnelIdText = document.getElementById("tunnel-container-id-text");

  try {
    const res = await fetch("/api/system/credentials");
    if (!res.ok) {
      const err = await res.json();
      showToast(`クレデンシャル取得エラー: ${err.error || res.statusText}`, "error");
      return;
    }
    const data = await res.json();

    if (azureBadge) {
      azureBadge.textContent = data.azure_speech_configured ? "🟢 設定済み" : "⚪ 未設定";
      azureBadge.style.background = data.azure_speech_configured ? "rgba(46,204,113,0.2)" : "rgba(255,255,255,0.06)";
      azureBadge.style.color = data.azure_speech_configured ? "#2ecc71" : "var(--text-dim)";
    }
    if (azureRegionInput) {
      azureRegionInput.value = data.azure_speech_region || "japaneast";
    }

    if (googleBadge) {
      const gOk = data.google_tts_configured || data.google_configured;
      googleBadge.textContent = gOk ? (data.has_google_json ? "🟢 JSONキー設定済" : "🟢 APIキー設定済") : "⚪ 未設定";
      googleBadge.style.background = gOk ? "rgba(46,204,113,0.2)" : "rgba(255,255,255,0.06)";
      googleBadge.style.color = gOk ? "#2ecc71" : "var(--text-dim)";
    }

    if (workerSecretInput) {
      workerSecretInput.value = data.worker_shared_secret || "";
    }
    if (webBaseUrlInput) {
      webBaseUrlInput.value = data.web_base_url || window.location.origin;
    }

    // Cloudflare Tunnel のステータス反映
    if (tunnelBadge) {
      const isConfigured = !!data.cloudflare_tunnel_configured;
      const isRunning = !!data.cloudflare_tunnel_running;
      const tStatus = data.cloudflare_tunnel_status || "not_created";

      if (isConfigured && isRunning) {
        tunnelBadge.textContent = "🟢 稼働中";
        tunnelBadge.style.background = "rgba(46,204,113,0.2)";
        tunnelBadge.style.color = "#2ecc71";
      } else if (isConfigured && !isRunning) {
        tunnelBadge.textContent = "🟡 停止中";
        tunnelBadge.style.background = "rgba(241,196,15,0.2)";
        tunnelBadge.style.color = "#f1c40f";
      } else {
        tunnelBadge.textContent = "⚪ 未設定";
        tunnelBadge.style.background = "rgba(255,255,255,0.06)";
        tunnelBadge.style.color = "var(--text-dim)";
      }

      if (btnRestartTunnel) {
        btnRestartTunnel.style.display = isConfigured ? "inline-block" : "none";
      }
      if (btnStopTunnel) {
        btnStopTunnel.style.display = (isConfigured && isRunning) ? "inline-block" : "none";
      }
      if (btnClearToken) {
        btnClearToken.style.display = isConfigured ? "inline-block" : "none";
      }

      if (tunnelTokenState) {
        tunnelTokenState.textContent = isConfigured ? `(設定済み: ${data.cloudflare_tunnel_token})` : "(未設定)";
      }
      if (tunnelInput) {
        tunnelInput.placeholder = isConfigured ? "設定済み (変更する場合のみ新しいTokenを入力)" : "未設定 (入力して保存すると自動起動します)";
      }

      if (tunnelRuntimeInfo) {
        if (tStatus !== "not_created") {
          tunnelRuntimeInfo.style.display = "block";
          if (tunnelStateText) {
            tunnelStateText.textContent = isRunning ? "running (正常稼働)" : tStatus;
            tunnelStateText.style.color = isRunning ? "#2ecc71" : "#e67e22";
          }
          if (tunnelIdSpan && tunnelIdText) {
            if (data.cloudflare_tunnel_container_id) {
              tunnelIdSpan.style.display = "inline";
              tunnelIdText.textContent = data.cloudflare_tunnel_container_id;
            } else {
              tunnelIdSpan.style.display = "none";
            }
          }
        } else {
          tunnelRuntimeInfo.style.display = "none";
        }
      }
    }

    if (data.worker_shared_secret) {
      window.currentWorkerSecret = data.worker_shared_secret;
    }
    updateWorkerOneliner(data.web_base_url, data.worker_shared_secret);
    updateClusterWorkerOneliner(data.worker_shared_secret);

    // システム全体エラー通知先
    const credErrorContact = document.getElementById("cred-error-contact-user-id");
    if (credErrorContact) {
      credErrorContact.value = (data.error_contact_user_id && data.error_contact_user_id !== "0") ? String(data.error_contact_user_id) : "";
    }

    // 早耳 Live (Hayamimi) STT
    const hayamimiBadge = document.getElementById("hayamimi-status-badge");
    const hayamimiWsUrl = document.getElementById("cred-hayamimi-ws-url");
    const hayamimiModel = document.getElementById("cred-hayamimi-model");
    const hayamimiTrans = document.getElementById("cred-hayamimi-trans-langs");
    const hayamimiGemini = document.getElementById("cred-hayamimi-gemini-key");
    const hayamimiToken = document.getElementById("cred-hayamimi-token");
    const hayamimiBuffer = document.getElementById("cred-hayamimi-buffer-sec");
    const hayamimiSpeakers = document.getElementById("cred-hayamimi-max-speakers");

    if (hayamimiBadge) {
      hayamimiBadge.textContent = data.hayamimi_configured ? "🟢 設定済み" : "⚪ 未設定";
      hayamimiBadge.style.background = data.hayamimi_configured ? "rgba(168,85,247,0.2)" : "rgba(255,255,255,0.06)";
      hayamimiBadge.style.color = data.hayamimi_configured ? "#c084fc" : "var(--text-dim)";
    }
    if (hayamimiWsUrl && data.hayamimi_ws_url !== undefined) hayamimiWsUrl.value = data.hayamimi_ws_url || "";
    if (hayamimiModel && data.hayamimi_model) hayamimiModel.value = data.hayamimi_model;
    if (hayamimiTrans && data.hayamimi_trans_langs !== undefined) hayamimiTrans.value = data.hayamimi_trans_langs || "";
    if (hayamimiGemini) hayamimiGemini.value = data.hayamimi_gemini_key || "";
    if (hayamimiToken) hayamimiToken.value = data.hayamimi_token || "";
    if (hayamimiBuffer && data.hayamimi_buffer_seconds) hayamimiBuffer.value = data.hayamimi_buffer_seconds;
    if (hayamimiSpeakers && data.hayamimi_max_speakers) hayamimiSpeakers.value = data.hayamimi_max_speakers;

    // HA Secret の保持とワンライナー更新
    if (data.ha_secret) {
      window.currentHaSecret = data.ha_secret;
      updateStandbyOneliner(data.ha_secret);
    }
  } catch (err) {
    console.error("loadCredentials error:", err);
    showToast(`クレデンシャル読み込み失敗: ${err.message}`, "error");
  }
}
window.loadCredentials = loadCredentials;

function generateNewWorkerSecret() {
  const chars = "abcdef0123456789";
  let secret = "";
  const cryptoObj = window.crypto || window.msCrypto;
  if (cryptoObj && cryptoObj.getRandomValues) {
    const arr = new Uint8Array(32);
    cryptoObj.getRandomValues(arr);
    secret = Array.from(arr, b => b.toString(16).padStart(2, '0')).join('');
  } else {
    for (let i = 0; i < 64; i++) {
      secret += chars.charAt(Math.floor(Math.random() * chars.length));
    }
  }

  const input = document.getElementById("cred-worker-secret");
  const webBaseUrlInput = document.getElementById("cred-web-base-url");
  if (input) input.value = secret;
  updateWorkerOneliner(webBaseUrlInput ? webBaseUrlInput.value : "", secret);
  showToast("新しい秘密鍵を生成しました（保存するまで反映されません）", "success");
}
window.generateNewWorkerSecret = generateNewWorkerSecret;

function copyWorkerOneliner() {
  const pre = document.getElementById("worker-oneliner-code");
  if (!pre) return;
  const text = pre.textContent;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(() => {
      showToast("ワンライナーコマンドをコピーしました 📋", "success");
    }).catch(err => {
      showToast("コピーに失敗しました", "error");
    });
  } else {
    const textarea = document.createElement("textarea");
    textarea.value = text;
    document.body.appendChild(textarea);
    textarea.select();
    document.execCommand("copy");
    document.body.removeChild(textarea);
    showToast("ワンライナーコマンドをコピーしました 📋", "success");
  }
}
window.copyWorkerOneliner = copyWorkerOneliner;

// パスワード/トークン表示・非表示トグル
function togglePasswordVisibility(inputId, btn) {
  const input = document.getElementById(inputId);
  if (!input) return;
  if (input.type === "password") {
    input.type = "text";
    if (btn) btn.textContent = "🔒";
  } else {
    input.type = "password";
    if (btn) btn.textContent = "👁️";
  }
}
window.togglePasswordVisibility = togglePasswordVisibility;

async function restartTunnelService() {
  if (!confirm("Cloudflare Tunnel を再起動しますか？")) return;
  showToast("🔄 Cloudflare Tunnel を再起動中...", "info");
  try {
    const res = await fetch("/api/system/tunnel/restart", { method: "POST" });
    const data = await res.json();
    if (res.ok && (data.status === "ok" || data.success)) {
      showToast(data.message || "Cloudflare Tunnel を再起動しました", "success");
      loadCredentials();
    } else {
      showToast(data.error || "Tunnel再起動に失敗しました", "error");
    }
  } catch (err) {
    showToast(`通信エラー: ${err.message}`, "error");
  }
}
window.restartTunnelService = restartTunnelService;

async function stopTunnelService() {
  if (!confirm("Cloudflare Tunnel を停止しますか？\n外部（WAN）からのアクセスが遮断されます。")) return;
  showToast("⏹️ Cloudflare Tunnel を停止中...", "info");
  try {
    const res = await fetch("/api/system/tunnel/stop", { method: "POST" });
    const data = await res.json();
    if (res.ok && (data.status === "ok" || data.success)) {
      showToast(data.message || "Cloudflare Tunnel を停止しました", "success");
      loadCredentials();
    } else {
      showToast(data.error || "Tunnel停止に失敗しました", "error");
    }
  } catch (err) {
    showToast(`通信エラー: ${err.message}`, "error");
  }
}
window.stopTunnelService = stopTunnelService;

async function clearTunnelToken() {
  if (!confirm("Cloudflare Tunnel Token をクリアしてトンネルを停止しますか？\n外部公開用トンネルが停止・破棄されます。")) return;
  showToast("🗑️ TokenをクリアしTunnelを停止中...", "info");
  try {
    const res = await fetch("/api/system/credentials", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cloudflare_tunnel_token: "" })
    });
    const data = await res.json();
    if (res.ok && (data.status === "ok" || data.success)) {
      showToast("Tunnel Token を削除し、トンネルを停止しました", "success");
      const inp = document.getElementById("cred-cloudflare-tunnel-token");
      if (inp) inp.value = "";
      loadCredentials();
    } else {
      showToast(data.error || "Token削除に失敗しました", "error");
    }
  } catch (err) {
    showToast(`通信エラー: ${err.message}`, "error");
  }
}
window.clearTunnelToken = clearTunnelToken;

async function saveCredentials(event) {
  event.preventDefault();
  const azureKey = document.getElementById("cred-azure-key")?.value?.trim() || "";
  const azureRegion = document.getElementById("cred-azure-region")?.value?.trim() || "japaneast";
  const googleJson = document.getElementById("cred-google-json")?.value?.trim() || "";
  const googleKey = document.getElementById("cred-google-key")?.value?.trim() || "";
  const workerSecret = document.getElementById("cred-worker-secret")?.value?.trim() || "";
  const webBaseUrl = document.getElementById("cred-web-base-url")?.value?.trim() || "";
  const adminPassword = document.getElementById("cred-admin-password")?.value?.trim() || "";
  const cfTunnelToken = document.getElementById("cred-cloudflare-tunnel-token")?.value?.trim();

  const payload = {
    azure_speech_region: azureRegion,
    worker_shared_secret: workerSecret,
    web_base_url: webBaseUrl
  };
  if (azureKey) payload.azure_speech_key = azureKey;
  if (googleJson) {
    payload.google_credentials_json = googleJson;
    payload.google_service_account_json = googleJson;
  }
  if (googleKey) payload.google_api_key = googleKey;
  if (adminPassword) payload.admin_password = adminPassword;
  if (cfTunnelToken !== undefined && cfTunnelToken !== "") {
    payload.cloudflare_tunnel_token = cfTunnelToken;
  }
  const credErrorContactVal = document.getElementById("cred-error-contact-user-id")?.value?.trim();
  if (credErrorContactVal !== undefined) {
    payload.error_contact_user_id = credErrorContactVal;
  }

  // 早耳 Live (Hayamimi) 設定
  const hWsUrl = document.getElementById("cred-hayamimi-ws-url")?.value?.trim();
  const hModel = document.getElementById("cred-hayamimi-model")?.value?.trim();
  const hTrans = document.getElementById("cred-hayamimi-trans-langs")?.value?.trim();
  const hGemini = document.getElementById("cred-hayamimi-gemini-key")?.value?.trim();
  const hToken = document.getElementById("cred-hayamimi-token")?.value?.trim();
  const hBuffer = document.getElementById("cred-hayamimi-buffer-sec")?.value?.trim();
  const hSpeakers = document.getElementById("cred-hayamimi-max-speakers")?.value?.trim();

  if (hWsUrl !== undefined) payload.hayamimi_ws_url = hWsUrl;
  if (hModel) payload.hayamimi_model = hModel;
  if (hTrans !== undefined) payload.hayamimi_trans_langs = hTrans;
  if (hGemini) payload.hayamimi_gemini_key = hGemini;
  if (hToken) payload.hayamimi_token = hToken;
  if (hBuffer) payload.hayamimi_buffer_seconds = hBuffer;
  if (hSpeakers) payload.hayamimi_max_speakers = hSpeakers;

  try {
    const res = await fetch("/api/system/credentials", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    const rawText = await res.text();
    let data = {};
    try {
      data = JSON.parse(rawText);
    } catch (_) {
      showToast(`サーバーエラー (${res.status}): ${rawText.slice(0, 120)}`, "error");
      return;
    }

    if (res.ok && (data.status === "ok" || data.success)) {
      showToast(data.message || "設定を保存し、ホットリロードを完了しました 💾", "success");
      const k1 = document.getElementById("cred-azure-key");
      const k2 = document.getElementById("cred-google-json");
      const k3 = document.getElementById("cred-google-key");
      const k4 = document.getElementById("cred-admin-password");
      const k5 = document.getElementById("cred-cloudflare-tunnel-token");
      const k6 = document.getElementById("cred-hayamimi-gemini-key");
      const k7 = document.getElementById("cred-hayamimi-token");
      if (k1) k1.value = "";
      if (k2) k2.value = "";
      if (k3) k3.value = "";
      if (k4) k4.value = "";
      if (k5) k5.value = "";
      if (k6) k6.value = "";
      if (k7) k7.value = "";
      loadCredentials();
    } else {
      showToast(data.error || "設定保存に失敗しました", "error");
    }
  } catch (err) {
    showToast(`通信エラー: ${err.message}`, "error");
  }
}
window.saveCredentials = saveCredentials;

// 障害・エラー通知先へのテストDM送信
async function testErrorAlert(isGuild) {
  const btn = document.getElementById(isGuild ? "btn-test-error-alert-guild" : "btn-test-error-alert-system");
  const input = document.getElementById(isGuild ? "cfg-error-contact-user-id" : "cred-error-contact-user-id");
  const originalHtml = btn ? btn.innerHTML : "";

  if (btn) {
    btn.disabled = true;
    btn.innerHTML = '<span>⏳ 送信中...</span>';
  }

  const targetUserId = input ? input.value.trim() : "";
  const payload = {};
  if (isGuild && typeof currentGuildId !== "undefined" && currentGuildId) {
    payload.guild_id = currentGuildId;
  }
  if (targetUserId) {
    payload.target_user_id = targetUserId;
  }

  try {
    const res = await fetch("/api/system/alert/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    const data = await res.json();
    if (res.ok && (data.status === "ok" || data.success)) {
      showToast(data.message || `Discord ユーザー (ID: ${data.target_user_id}) 宛てにテストDMを送信しました！`, "success");
    } else {
      showToast(data.error || "テスト送信に失敗しました", "error");
    }
  } catch (err) {
    showToast(`通信エラー: ${err.message}`, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = originalHtml;
    }
  }
}
window.testErrorAlert = testErrorAlert;

async function testCredential(provider) {
  const isHayamimi = provider.toLowerCase() === "hayamimi";
  if (isHayamimi) {
    showToast(`⚡ 早耳 Live への接続テストを実行中...`, "success");
  } else {
    showToast(`⚡ ${provider.toUpperCase()} のテスト音声合成を実行中...`, "success");
  }

  const payload = { provider: provider };
  if (isHayamimi) {
    const wsUrl = document.getElementById("cred-hayamimi-ws-url")?.value?.trim();
    const model = document.getElementById("cred-hayamimi-model")?.value?.trim();
    const transLangs = document.getElementById("cred-hayamimi-trans-langs")?.value?.trim();
    const geminiKey = document.getElementById("cred-hayamimi-gemini-key")?.value?.trim();
    const token = document.getElementById("cred-hayamimi-token")?.value?.trim();
    if (wsUrl) payload.ws_url = wsUrl;
    if (model) payload.model = model;
    if (transLangs !== undefined) payload.trans_langs = transLangs;
    if (geminiKey) payload.gemini_key = geminiKey;
    if (token) payload.token = token;
  }

  try {
    const res = await fetch("/api/system/credentials/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    const rawText = await res.text();
    let data = {};
    try {
      data = JSON.parse(rawText);
    } catch (_) {
      showToast(`サーバーエラー (${res.status}): ${rawText.slice(0, 120)}`, "error");
      return;
    }

    if (res.ok && (data.status === "ok" || data.success)) {
      if (isHayamimi) {
        showToast(`✅ ${data.message} (遅延: ${data.latency_ms}ms)`, "success");
      } else {
        showToast(`✅ ${provider.toUpperCase()} 疎通成功！ (遅延: ${data.latency_ms}ms, 形式: ${data.format})`, "success");
        if (data.audio_base64) {
          const audio = new Audio(`data:audio/${data.format};base64,${data.audio_base64}`);
          audio.play().catch(e => console.warn("Audio play prevented:", e));
        }
      }
    } else {
      showToast(`❌ ${isHayamimi ? "早耳 Live" : provider.toUpperCase()} テスト失敗: ${data.error || data.message || res.statusText}`, "error");
    }
  } catch (err) {
    showToast(`通信エラー: ${err.message}`, "error");
  }
}
window.testCredential = testCredential;

// ============================================================
// 🎯 音声合成 4段階 Tier ルーティング動的制御 (エンジン別)
// ============================================================
let tierRoutingData = {
  currentEngine: "default",
  engines: {},
  defaultOrder: ["gpu_ram", "cpu_ram", "gpu_ssd", "cpu_ssd"],
  supportedEngines: [
    { id: "default", name: "共通デフォルト", icon: "🌐" },
    { id: "coeiroink", name: "COEIROINK", icon: "🎨" },
    { id: "voicevox", name: "VOICEVOX", icon: "🔊" },
    { id: "sharevox", name: "SHAREVOX", icon: "📢" }
  ],
  metadata: {
    "gpu_ram": { name: "GPU + RAMDisk", description: "GPU高速推論 & メモリ常駐 (最速・即時応答)", badge: "最速", badge_color: "#00ffcc" },
    "cpu_ram": { name: "CPU + RAMDisk", description: "CPU高速推論 & メモリ常駐 (GPU温存・即時応答)", badge: "高速", badge_color: "#5865f2" },
    "gpu_ssd": { name: "GPU + SSD", description: "GPU高速推論 & SSDモデル (中速・大容量モデル)", badge: "中速", badge_color: "#f39c12" },
    "cpu_ssd": { name: "CPU + SSD", description: "汎用CPU & SSDモデル (低速フォールバック)", badge: "最小", badge_color: "#95a5a6" }
  }
};

async function loadTierRouting() {
  const container = document.getElementById("tier-items-container");
  if (!container) return;

  try {
    const res = await fetch("/api/system/tier_routing");
    if (!res.ok) {
      if (res.status === 403) return; // 非管理者時は何もしない
      throw new Error(`HTTP ${res.status}`);
    }
    const data = await res.json();
    if (data.status === "ok") {
      tierRoutingData.engines = data.engines || {};
      tierRoutingData.defaultOrder = data.default_order || tierRoutingData.defaultOrder;
      if (data.supported_engines) tierRoutingData.supportedEngines = data.supported_engines;
      if (data.metadata) tierRoutingData.metadata = data.metadata;

      // 現在選択エンジンが未初期化なら default
      if (!tierRoutingData.currentEngine || !tierRoutingData.engines[tierRoutingData.currentEngine]) {
        tierRoutingData.currentEngine = "default";
      }

      renderTierEngineButtons();
      renderTierRoutingItems();
    }
  } catch (err) {
    console.warn("loadTierRouting failed:", err);
    if (container) {
      container.innerHTML = `<div style="color:var(--text-danger);font-size:12px;padding:12px;">Tier ルーティング設定の取得に失敗しました: ${err.message}</div>`;
    }
  }
}

function renderTierEngineButtons() {
  const btnContainer = document.getElementById("tier-engine-buttons");
  if (!btnContainer) return;

  btnContainer.innerHTML = tierRoutingData.supportedEngines.map(eng => {
    const isSelected = eng.id === tierRoutingData.currentEngine;
    const activeStyle = isSelected
      ? "background:#5865f2;color:#fff;border-color:#5865f2;font-weight:600;box-shadow:0 0 8px rgba(88,101,242,0.5);"
      : "background:rgba(255,255,255,0.05);color:var(--text-muted);border:1px solid rgba(255,255,255,0.1);";
    return `
      <button type="button" class="btn btn-sm" onclick="selectTierEngine('${eng.id}')" style="display:inline-flex;align-items:center;gap:6px;border-radius:6px;padding:5px 12px;font-size:12px;transition:all 0.2s;${activeStyle}">
        <span>${eng.icon || "⚙️"}</span>
        <span>${eng.name}</span>
      </button>
    `;
  }).join("");
}

function selectTierEngine(engId) {
  tierRoutingData.currentEngine = engId;
  renderTierEngineButtons();
  renderTierRoutingItems();
}

function renderTierRoutingItems() {
  const container = document.getElementById("tier-items-container");
  if (!container) return;

  const eng = tierRoutingData.currentEngine || "default";
  let order = tierRoutingData.engines[eng];
  if (!order || !Array.isArray(order) || order.length !== 4) {
    order = [...tierRoutingData.defaultOrder];
    tierRoutingData.engines[eng] = order;
  }

  const itemsHtml = order.map((tierKey, idx) => {
    const meta = tierRoutingData.metadata[tierKey] || {
      name: tierKey,
      description: "",
      badge: `Tier ${idx + 1}`,
      badge_color: "#5865f2"
    };

    const isFirst = idx === 0;
    const isLast = idx === order.length - 1;

    return `
      <div style="background:rgba(0,0,0,0.25);border:1px solid rgba(255,255,255,0.07);border-radius:8px;padding:12px 16px;display:flex;align-items:center;justify-content:space-between;gap:14px;transition:all 0.2s;box-shadow:0 2px 6px rgba(0,0,0,0.15);" id="tier-item-${tierKey}">
        <div style="display:flex;align-items:center;gap:12px;min-width:0;flex:1;">
          <div style="display:flex;align-items:center;justify-content:center;width:28px;height:28px;border-radius:50%;background:rgba(255,255,255,0.1);font-weight:700;font-size:13px;color:var(--text-normal);">
            ${idx + 1}
          </div>
          <div style="min-width:0;flex:1;">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <span style="font-weight:700;font-size:14px;color:var(--text-normal);">${meta.name}</span>
              <span class="badge" style="background:${meta.badge_color}22;color:${meta.badge_color};border:1px solid ${meta.badge_color}55;font-size:11px;padding:2px 8px;border-radius:10px;font-weight:600;">
                ${meta.badge}
              </span>
              <code style="font-size:10px;color:var(--text-dim);background:rgba(0,0,0,0.3);padding:2px 6px;border-radius:4px;">${tierKey}</code>
            </div>
            <div style="font-size:12px;color:var(--text-muted);margin-top:2px;">
              ${meta.description}
            </div>
          </div>
        </div>

        <div style="display:flex;gap:6px;align-items:center;">
          <button type="button" class="btn btn-secondary btn-sm" onclick="moveTierItem(${idx}, -1)" ${isFirst ? 'disabled style="opacity:0.3;cursor:not-allowed;"' : ''} title="優先度を上げる (上へ移動)" style="padding:4px 8px;font-size:12px;">
            ▲
          </button>
          <button type="button" class="btn btn-secondary btn-sm" onclick="moveTierItem(${idx}, 1)" ${isLast ? 'disabled style="opacity:0.3;cursor:not-allowed;"' : ''} title="優先度を下げる (下へ移動)" style="padding:4px 8px;font-size:12px;">
            ▼
          </button>
        </div>
      </div>
    `;
  }).join("");

  container.innerHTML = itemsHtml;
}

function moveTierItem(idx, direction) {
  const eng = tierRoutingData.currentEngine || "default";
  const order = tierRoutingData.engines[eng];
  if (!order) return;

  const targetIdx = idx + direction;
  if (targetIdx < 0 || targetIdx >= order.length) return;

  // 要素のスワップ
  const temp = order[idx];
  order[idx] = order[targetIdx];
  order[targetIdx] = temp;

  renderTierRoutingItems();
}

function resetTierRoutingCurrent() {
  const eng = tierRoutingData.currentEngine || "default";
  tierRoutingData.engines[eng] = [...tierRoutingData.defaultOrder];
  renderTierRoutingItems();
  showToast(`🔄 [${eng.toUpperCase()}] の優先順位をデフォルトにリセットしました (保存ボタンで確定)`, "info");
}

function applyTierRoutingToAllEngines() {
  const currentEng = tierRoutingData.currentEngine || "default";
  const currentOrder = tierRoutingData.engines[currentEng];
  if (!currentOrder) return;

  tierRoutingData.supportedEngines.forEach(eng => {
    tierRoutingData.engines[eng.id] = [...currentOrder];
  });

  renderTierRoutingItems();
  showToast(`📋 全エンジンに [${currentEng.toUpperCase()}] の順序をコピーしました (保存ボタンで確定)`, "success");
}

async function saveCurrentTierRouting() {
  const eng = tierRoutingData.currentEngine || "default";
  const btn = document.getElementById("btn-save-tier-routing");
  if (btn) btn.disabled = true;

  try {
    const payload = {
      engines: tierRoutingData.engines
    };

    const res = await fetch("/api/system/tier_routing", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });

    const data = await res.json();
    if (res.ok && data.status === "ok") {
      tierRoutingData.engines = data.engines || tierRoutingData.engines;
      showToast(`💾 Tier ルーティング順序を保存しました！ (即座に有効化)`, "success");
      renderTierRoutingItems();
    } else {
      showToast(`❌ 保存失敗: ${data.message || res.statusText}`, "error");
    }
  } catch (err) {
    showToast(`通信エラー: ${err.message}`, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

window.loadTierRouting = loadTierRouting;
window.selectTierEngine = selectTierEngine;
window.moveTierItem = moveTierItem;
window.resetTierRoutingCurrent = resetTierRoutingCurrent;
window.applyTierRoutingToAllEngines = applyTierRoutingToAllEngines;
window.saveCurrentTierRouting = saveCurrentTierRouting;

// タブ非アクティブ時の省電力制御 & フォアグラウンド復帰時の即時同期
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) {
    if (systemMetricsTimer && typeof fetchSystemMetrics === "function") {
      fetchSystemMetrics();
    }
    const logCheck = document.getElementById("log-auto-refresh-check");
    if (logCheck && logCheck.checked && typeof loadLogs === "function") {
      loadLogs();
    }
    const workerLogCheck = document.getElementById("worker-log-auto-refresh");
    if (workerLogCheck && workerLogCheck.checked && typeof loadWorkerLogs === "function") {
      loadWorkerLogs(true);
    }
  }
});

// ==============================================================================
// Modal サーバーレス GPU ワーカー管理 UI (XSSゼロ: DOM API のみ使用)
// ==============================================================================
let _modalPollTimer = null;
let _modalCurrentScope = "volunteer";
let _modalIsAdmin = false;
const _modalForceDeleteIds = new Set();

function _modalEl(tag, opts) {
  const el = document.createElement(tag);
  if (!opts) return el;
  if (opts.className) el.className = opts.className;
  if (opts.text !== undefined) el.textContent = String(opts.text);
  if (opts.style) el.setAttribute("style", opts.style);
  if (opts.type) el.setAttribute("type", opts.type);
  if (opts.title) el.setAttribute("title", opts.title);
  if (opts.value !== undefined) el.value = String(opts.value);
  return el;
}

function _modalStatusMeta(status) {
  switch (status) {
    case "deployed": return { text: "稼働可能 (待機中$0)", color: "#2ecc71", bg: "rgba(46,204,113,0.16)" };
    case "deploying": return { text: "デプロイ中...", color: "#38bdf8", bg: "rgba(56,189,248,0.16)" };
    case "syncing_models": return { text: "モデル同期中...", color: "#a855f7", bg: "rgba(168,85,247,0.16)" };
    case "stopped": return { text: "停止中", color: "#94a3b8", bg: "rgba(148,163,184,0.16)" };
    case "budget_paused": return { text: "予算上限停止", color: "#f59e0b", bg: "rgba(245,158,11,0.18)" };
    case "error": return { text: "エラー", color: "#ff6b6b", bg: "rgba(255,107,107,0.18)" };
    default: return { text: "登録済み (未デプロイ)", color: "#cbd5e1", bg: "rgba(203,213,225,0.14)" };
  }
}

// サーバーは UTC の "YYYY-MM-DD HH:MM:SS" を返すため、閲覧者の現地時刻で表示する
function _modalLocalTime(utcText) {
  if (!utcText) return "-";
  const d = new Date(`${String(utcText).replace(" ", "T")}Z`);
  return Number.isNaN(d.getTime()) ? String(utcText) : d.toLocaleString("ja-JP");
}

function _isModalBusy(w) {
  return w.status === "deploying" || w.status === "syncing_models";
}

function _readModalFormPayload() {
  const label = (document.getElementById("modal-input-label")?.value || "").trim();
  const tokenId = (document.getElementById("modal-input-token-id")?.value || "").trim();
  const tokenSecret = (document.getElementById("modal-input-token-secret")?.value || "").trim();
  const gpuType = document.getElementById("modal-input-gpu")?.value || "T4";
  const syncMode = document.getElementById("modal-input-sync-mode")?.value || "all";
  const scaledown = parseInt(document.getElementById("modal-input-scaledown")?.value || "90", 10);
  const routingMode = document.getElementById("modal-input-routing")?.value || "burst_only";
  const budget = parseFloat(document.getElementById("modal-input-budget")?.value || "28");
  const guildId = (document.getElementById("modal-input-guild-id")?.value || "").trim();
  const autoResume = Boolean(document.getElementById("modal-input-auto-resume")?.checked);
  const allowBackground = Boolean(document.getElementById("modal-input-allow-background")?.checked);
  const isAdminChk = document.getElementById("modal-input-is-admin-worker");
  const isAdminWorker = Boolean(_modalIsAdmin && isAdminChk && isAdminChk.checked);
  const engines = [];
  if (document.getElementById("modal-eng-voicevox")?.checked) engines.push("voicevox");
  if (document.getElementById("modal-eng-coeiroink")?.checked) engines.push("coeiroink");
  if (document.getElementById("modal-eng-sharevox")?.checked) engines.push("sharevox");
  const payload = {
    label,
    token_id: tokenId,
    token_secret: tokenSecret,
    gpu_type: gpuType,
    engines,
    coeiroink_sync_mode: syncMode,
    scaledown_seconds: Number.isNaN(scaledown) ? 90 : scaledown,
    routing_mode: routingMode,
    monthly_budget_usd: Number.isNaN(budget) ? 28.0 : budget,
    auto_resume_monthly: autoResume,
    allow_background: allowBackground,
    exclusive_guild_id: guildId || null,
  };
  if (_modalIsAdmin) {
    payload.is_admin_worker = isAdminWorker;
  }
  return payload;
}

function _stopModalPolling() {
  if (_modalPollTimer) {
    clearInterval(_modalPollTimer);
    _modalPollTimer = null;
  }
}

function _scheduleModalPolling(scope, hasBusy) {
  _modalCurrentScope = scope;
  if (!hasBusy) {
    _stopModalPolling();
    return;
  }
  if (_modalPollTimer) return;
  _modalPollTimer = setInterval(() => {
    if (document.hidden) return;
    loadModalWorkers(_modalCurrentScope, true);
  }, 5000);
}

function _setModalFeedback(msg, isError) {
  const fb = document.getElementById("modal-verify-feedback");
  if (!fb) return;
  fb.textContent = msg;
  fb.style.color = isError ? "#ff7878" : "#2ecc71";
}

async function verifyModalToken() {
  const btn = document.getElementById("modal-btn-verify");
  const tid = (document.getElementById("modal-input-token-id")?.value || "").trim();
  const tsec = (document.getElementById("modal-input-token-secret")?.value || "").trim();
  if (!tid || !tsec) {
    _setModalFeedback("Token ID と Token Secret の両方を入力してください。", true);
    return;
  }
  if (btn) btn.disabled = true;
  _setModalFeedback("Modal へ接続確認中...", false);
  try {
    const resp = await fetch("/api/modal/workers/verify", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token_id: tid, token_secret: tsec }),
    });
    const data = await resp.json();
    if (!resp.ok || !data.ok) {
      _setModalFeedback(data.message || `接続失敗 (HTTP ${resp.status})`, true);
      showToast(data.message || "Modal 接続テストに失敗しました", "error");
    } else {
      const wsInfo = data.workspace ? ` (Workspace: ${data.workspace})` : "";
      _setModalFeedback(`接続成功${wsInfo}`, false);
      showToast("Modal アカウントへの接続を確認しました", "success");
    }
  } catch (e) {
    _setModalFeedback(`通信エラー: ${e.message}`, true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function createModalWorker() {
  const btn = document.getElementById("modal-btn-create");
  const payload = _readModalFormPayload();
  if (!payload.label || !payload.token_id || !payload.token_secret) {
    _setModalFeedback("表示名・Token ID・Token Secret は必須です。", true);
    return;
  }
  if (payload.engines.length === 0) {
    _setModalFeedback("少なくとも 1 つのエンジンを選択してください。", true);
    return;
  }
  if (btn) btn.disabled = true;
  try {
    const resp = await fetch("/api/modal/workers", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await resp.json();
    if (!resp.ok) {
      _setModalFeedback(data.message || `登録失敗 (HTTP ${resp.status})`, true);
      showToast(data.message || "Modal ワーカー登録に失敗しました", "error");
      return;
    }
    const secInput = document.getElementById("modal-input-token-secret");
    const idInput = document.getElementById("modal-input-token-id");
    if (secInput) secInput.value = "";
    if (idInput) idInput.value = "";
    _setModalFeedback("登録しました。下の一覧から「デプロイ」を押すと自動構築が始まります。", false);
    showToast("Modal ワーカーを暗号化登録しました", "success");
    loadModalWorkers("volunteer");
  } catch (e) {
    _setModalFeedback(`通信エラー: ${e.message}`, true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function _modalPostAction(url, method, okMsg, scope, btn) {
  if (btn) btn.disabled = true;
  try {
    const resp = await fetch(url, { method: method || "POST" });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      showToast(data.message || `操作に失敗しました (HTTP ${resp.status})`, "error");
      return data;
    }
    showToast(data.message || okMsg, "success");
    loadModalWorkers(scope);
    return data;
  } catch (e) {
    showToast(`通信エラー: ${e.message}`, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function _updateModalBudgetAndMode(workerId, patchBody, scope, btn, andRedeploy) {
  if (btn) btn.disabled = true;
  try {
    const resp = await fetch(`/api/modal/workers/${encodeURIComponent(workerId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patchBody),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      showToast(data.message || `設定更新に失敗しました (HTTP ${resp.status})`, "error");
      return;
    }
    if (andRedeploy) {
      const dResp = await fetch(`/api/modal/workers/${encodeURIComponent(workerId)}/deploy`, { method: "POST" });
      const dData = await dResp.json().catch(() => ({}));
      if (!dResp.ok) {
        showToast(`設定は保存しましたが再デプロイ開始に失敗しました: ${dData.message || `HTTP ${dResp.status}`}`, "error");
      } else {
        showToast("設定を保存し、再デプロイを開始しました", "success");
      }
      loadModalWorkers(scope);
      return;
    }
    if (data.needs_redeploy) {
      showToast("設定を保存しました。エンジン・GPU・待機秒の変更は「🚀 再デプロイ」で反映されます", "success");
    } else {
      showToast("Modal ワーカー設定を更新しました", "success");
    }
    loadModalWorkers(scope);
  } catch (e) {
    showToast(`通信エラー: ${e.message}`, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

function _buildModalWorkerCard(w, scope) {
  const card = _modalEl("div", {
    style: "background:rgba(0,0,0,0.22);border:1px solid rgba(255,255,255,0.08);border-radius:8px;padding:14px;margin-bottom:10px;"
  });

  // 上段: タイトル + 状態バッジ
  const header = _modalEl("div", {
    style: "display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:8px;"
  });
  const titleWrap = _modalEl("div", { style: "display:flex;align-items:center;gap:8px;flex-wrap:wrap;" });
  titleWrap.appendChild(_modalEl("strong", { text: w.label || w.app_name || w.worker_id, style: "font-size:14px;" }));
  titleWrap.appendChild(_modalEl("span", {
    className: "badge",
    text: `${w.gpu_type || "T4"} / ${(w.engines || []).join("+").toUpperCase()}`,
    style: "background:rgba(56,189,248,0.16);color:#38bdf8;font-size:11px;padding:2px 7px;"
  }));
  if (w.exclusive_guild_id) {
    titleWrap.appendChild(_modalEl("span", {
      className: "badge",
      text: `専用: ${w.exclusive_guild_id}`,
      style: "background:rgba(168,85,247,0.18);color:#c084fc;font-size:11px;padding:2px 7px;"
    }));
  }
  if (scope === "admin" && w.owner_name) {
    titleWrap.appendChild(_modalEl("span", {
      text: `所有者: ${w.owner_name}`,
      style: "font-size:11px;color:var(--text-dim);"
    }));
  }
  if (w.template_update_available) {
    titleWrap.appendChild(_modalEl("span", {
      className: "badge",
      text: `⬆️ テンプレート更新あり (v${w.latest_template_version || ""})`,
      style: "background:rgba(245,158,11,0.18);color:#fbbf24;border:1px solid rgba(245,158,11,0.35);font-size:11px;padding:2px 7px;"
    }));
  }
  if (w.models_pending_redeploy) {
    titleWrap.appendChild(_modalEl("span", {
      className: "badge",
      text: `📦 再デプロイ待ちのモデル ${w.models_pending_redeploy}件`,
      title: "同期したモデルは再デプロイ後に使えるようになります",
      style: "background:rgba(168,85,247,0.18);color:#c084fc;font-size:11px;padding:2px 7px;"
    }));
  }
  const stMeta = _modalStatusMeta(w.status);
  // デプロイ・同期・予算停止などの非通常状態はウォーム表示より常に優先
  const showWarm = w.status === "deployed" && Boolean(w.is_warm);
  const stBadge = _modalEl("span", {
    className: "badge",
    text: showWarm ? "ウォーム稼働中" : stMeta.text,
    style: `background:${showWarm ? "rgba(34,211,238,0.2)" : stMeta.bg};color:${showWarm ? "#22d3ee" : stMeta.color};font-size:11px;padding:3px 8px;font-weight:600;`
  });
  header.appendChild(titleWrap);
  header.appendChild(stBadge);
  card.appendChild(header);

  // メタ情報
  const metaLine = _modalEl("div", {
    style: "font-size:11px;color:var(--text-muted);margin-bottom:8px;display:flex;flex-wrap:wrap;gap:12px;"
  });
  metaLine.appendChild(_modalEl("span", { text: `App: ${w.app_name || "-"}` }));
  const tplVerText = w.deployed_template_version ? `v${w.deployed_template_version}` : "未記録";
  metaLine.appendChild(_modalEl("span", { text: `テンプレート: ${tplVerText}` }));
  metaLine.appendChild(_modalEl("span", { text: `最終デプロイ: ${_modalLocalTime(w.last_deployed_at)}` }));
  metaLine.appendChild(_modalEl("span", { text: `Token: ${w.token_id_masked || "****"}` }));
  metaLine.appendChild(_modalEl("span", { text: `モード: ${w.routing_mode || "burst_only"}` }));
  metaLine.appendChild(_modalEl("span", { text: `待機停止: ${w.scaledown_seconds || 90}s` }));
  if ((w.engines || []).includes("coeiroink")) {
    metaLine.appendChild(_modalEl("span", { text: `COEIROINK同期: ${w.synced_models_count || 0}モデル (${w.coeiroink_sync_mode || "all"})` }));
  }
  card.appendChild(metaLine);

  // 今月の消費メーター (公式 Billing API 実額 + 同期後リアルタイム増分 / 未同期時は推定値)
  const budget = Math.max(1.0, Number(w.monthly_budget_usd || 28.0));
  const isApiHybrid = w.billing_source === "api_hybrid" && w.api_metered_cost_usd !== null && w.api_metered_cost_usd !== undefined;
  const used = Math.max(0.0, Number((isApiHybrid ? w.effective_cost_usd : (w.effective_cost_usd ?? w.est_cost_usd)) || 0.0));
  const pct = Math.min(100, Math.round((used / budget) * 100));
  const barColor = pct >= 90 ? "#ff6b6b" : pct >= 70 ? "#f59e0b" : "#06b6d4";
  const meterWrap = _modalEl("div", { style: "margin-bottom:10px;" });
  const meterLabel = _modalEl("div", {
    style: "display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px;font-size:11px;margin-bottom:4px;color:var(--text-muted);"
  });
  const srcNote = isApiHybrid
    ? `公式実額同期済・実請求$${Number(w.api_billed_cost_usd || 0).toFixed(2)}`
    : "推定値";
  meterLabel.appendChild(_modalEl("span", { text: `今月消費 (${w.usage_year_month || "UTC"} / ${srcNote}): $${used.toFixed(3)} / $${budget.toFixed(2)} (${pct}%)` }));
  meterLabel.appendChild(_modalEl("span", { text: `推定GPU時間: ${(Number(w.est_gpu_seconds || 0) / 60).toFixed(1)}分 / ${w.request_count || 0}回` }));
  meterWrap.appendChild(meterLabel);
  const track = _modalEl("div", {
    style: "width:100%;height:7px;background:rgba(255,255,255,0.08);border-radius:4px;overflow:hidden;"
  });
  track.appendChild(_modalEl("div", {
    style: `width:${pct}%;height:100%;background:${barColor};transition:width 0.3s ease;`
  }));
  meterWrap.appendChild(track);
  card.appendChild(meterWrap);

  // エラー表示
  if (w.last_error) {
    card.appendChild(_modalEl("div", {
      text: `直近エラー: ${w.last_error}`,
      style: "font-size:11px;color:#ff8a8a;background:rgba(255,107,107,0.1);border:1px solid rgba(255,107,107,0.3);padding:6px 8px;border-radius:6px;margin-bottom:8px;white-space:pre-wrap;word-break:break-word;"
    }));
  }

  // 操作ボタン群
  const actions = _modalEl("div", { style: "display:flex;gap:8px;flex-wrap:wrap;align-items:center;" });
  const isBusy = _isModalBusy(w);

  const deployBtn = _modalEl("button", {
    type: "button",
    className: "btn btn-primary btn-sm",
    text: w.status === "deployed" ? "🚀 再デプロイ" : "🚀 デプロイ",
    style: "padding:4px 10px;font-size:11px;"
  });
  deployBtn.disabled = isBusy;
  deployBtn.addEventListener("click", () => {
    _modalPostAction(`/api/modal/workers/${encodeURIComponent(w.worker_id)}/deploy`, "POST", "デプロイを開始しました", scope, deployBtn);
  });
  actions.appendChild(deployBtn);

  if ((w.engines || []).includes("coeiroink")) {
    const syncBtn = _modalEl("button", {
      type: "button",
      className: "btn btn-secondary btn-sm",
      text: "📦 モデル同期",
      style: "padding:4px 10px;font-size:11px;"
    });
    syncBtn.disabled = isBusy;
    syncBtn.addEventListener("click", () => {
      _modalPostAction(`/api/modal/workers/${encodeURIComponent(w.worker_id)}/sync-models`, "POST", "モデル同期を開始しました", scope, syncBtn);
    });
    actions.appendChild(syncBtn);
  }

  const syncBillBtn = _modalEl("button", {
    type: "button",
    className: "btn btn-secondary btn-sm",
    text: "💳 残高同期",
    style: "padding:4px 10px;font-size:11px;"
  });
  syncBillBtn.addEventListener("click", () => {
    _modalPostAction(`/api/modal/workers/${encodeURIComponent(w.worker_id)}/sync-billing`, "POST", "Modal 公式請求サマリーと同期しました", scope, syncBillBtn);
  });
  actions.appendChild(syncBillBtn);

  const stopBtn = _modalEl("button", {
    type: "button",
    className: "btn btn-secondary btn-sm",
    text: "⏹️ 停止",
    style: "padding:4px 10px;font-size:11px;"
  });
  stopBtn.disabled = isBusy;
  stopBtn.addEventListener("click", () => {
    _modalPostAction(`/api/modal/workers/${encodeURIComponent(w.worker_id)}/stop`, "POST", "停止しました", scope, stopBtn);
  });
  actions.appendChild(stopBtn);

  // インライン 2 段階確認で完全撤去 (native confirm() 不使用・強制削除状態はポーリング再描画後も維持)
  const initialForce = _modalForceDeleteIds.has(w.worker_id);
  const delBtn = _modalEl("button", {
    type: "button",
    className: "btn btn-secondary btn-sm",
    text: initialForce ? "🗑️ 登録だけ削除" : "🗑️ 完全撤去",
    style: "padding:4px 10px;font-size:11px;color:#ff6b6b;border-color:rgba(255,107,107,0.4);"
  });
  delBtn.disabled = isBusy;
  let delArmed = false;
  let delTimer = null;
  delBtn.addEventListener("click", () => {
    const isForce = _modalForceDeleteIds.has(w.worker_id);
    if (!delArmed) {
      delArmed = true;
      delBtn.textContent = "⚠️ もう一度押して削除";
      delBtn.style.background = "rgba(255,107,107,0.22)";
      delTimer = setTimeout(() => {
        delArmed = false;
        delBtn.textContent = _modalForceDeleteIds.has(w.worker_id) ? "🗑️ 登録だけ削除" : "🗑️ 完全撤去";
        delBtn.style.background = "";
      }, 5000);
      return;
    }
    if (delTimer) clearTimeout(delTimer);
    delArmed = false;
    delBtn.style.background = "";
    const delUrl = `/api/modal/workers/${encodeURIComponent(w.worker_id)}${isForce ? "?force=1" : ""}`;
    const okMsg = isForce ? "登録を削除しました" : "Modal ワーカーを完全撤去しました";
    _modalPostAction(delUrl, "DELETE", okMsg, scope, delBtn).then((data) => {
      if (data && data.can_force) {
        _modalForceDeleteIds.add(w.worker_id);
      } else if (data && data.status === "ok") {
        _modalForceDeleteIds.delete(w.worker_id);
      }
      delBtn.textContent = _modalForceDeleteIds.has(w.worker_id) ? "🗑️ 登録だけ削除" : "🗑️ 完全撤去";
    });
  });
  actions.appendChild(delBtn);

  card.appendChild(actions);

  // 折りたたみ設定編集パネル (SHAREVOX ON/OFF・GPU・同期・ルーティング・予算)
  const editDetails = _modalEl("details", {
    className: "modal-worker-edit",
    style: "margin-top:8px;background:rgba(0,0,0,0.18);border:1px solid rgba(255,255,255,0.06);border-radius:6px;padding:8px 10px;font-size:11px;"
  });
  editDetails.appendChild(_modalEl("summary", {
    text: "⚙️ 設定を編集（エンジン / GPU / 同期 / ルーティング / 予算）",
    style: "cursor:pointer;color:var(--text-normal);font-weight:600;"
  }));

  const editBody = _modalEl("div", { style: "margin-top:10px;display:flex;flex-direction:column;gap:8px;" });

  // エンジンチェックボックス行
  const engRow = _modalEl("div", { style: "display:flex;flex-wrap:wrap;gap:12px;align-items:center;" });
  engRow.appendChild(_modalEl("span", { text: "搭載エンジン:", style: "color:var(--text-muted);font-weight:600;" }));
  const currentEngines = new Set((w.engines || []).map(e => String(e).toLowerCase()));
  const engChecks = {};
  for (const [engKey, engLabel] of [
    ["voicevox", "VOICEVOX"],
    ["coeiroink", "COEIROINK"],
    ["sharevox", "SHAREVOX (任意)"],
  ]) {
    const lbl = _modalEl("label", { style: "display:inline-flex;align-items:center;gap:4px;cursor:pointer;" });
    const chk = _modalEl("input", { type: "checkbox" });
    chk.checked = currentEngines.has(engKey);
    chk.disabled = isBusy;
    engChecks[engKey] = chk;
    lbl.appendChild(chk);
    lbl.appendChild(_modalEl("span", { text: engLabel }));
    engRow.appendChild(lbl);
  }
  editBody.appendChild(engRow);

  // 詳細設定グリッド
  const grid = _modalEl("div", {
    style: "display:grid;grid-template-columns:repeat(auto-fit, minmax(150px, 1fr));gap:8px;"
  });

  function _makeField(labelText, inputEl) {
    const wrap = _modalEl("div");
    wrap.appendChild(_modalEl("label", {
      text: labelText,
      style: "display:block;color:var(--text-muted);margin-bottom:3px;font-size:11px;"
    }));
    wrap.appendChild(inputEl);
    return wrap;
  }

  function _makeSelect(options, selectedVal) {
    const sel = _modalEl("select", { className: "form-input", style: "padding:4px 6px;font-size:11px;" });
    for (const [val, txt] of options) {
      const opt = _modalEl("option", { value: val, text: txt });
      if (String(val) === String(selectedVal)) opt.selected = true;
      sel.appendChild(opt);
    }
    sel.disabled = isBusy;
    return sel;
  }

  const gpuSel = _makeSelect([
    ["T4", "T4 (16GB / 最安)"],
    ["L4", "L4 (24GB)"],
    ["A10G", "A10G (24GB / 高速)"],
  ], w.gpu_type || "T4");
  grid.appendChild(_makeField("GPU 種別", gpuSel));

  const syncSel = _makeSelect([
    ["all", "全モデル同期 (既定)"],
    ["pinned", "頻用・ピン留めのみ"],
  ], w.coeiroink_sync_mode || "all");
  grid.appendChild(_makeField("COEIROINK 同期", syncSel));

  const sdInput = _modalEl("input", {
    type: "number",
    className: "form-input",
    value: String(w.scaledown_seconds || 90),
    style: "padding:4px 6px;font-size:11px;"
  });
  sdInput.setAttribute("min", "20");
  sdInput.setAttribute("max", "300");
  sdInput.disabled = isBusy;
  grid.appendChild(_makeField("アイドル待機秒 (20-300)", sdInput));

  const routeSel = _makeSelect([
    ["burst_only", "burst_only (溢れ時のみ)"],
    ["primary_gpu", "primary_gpu (主力GPU)"],
  ], w.routing_mode || "burst_only");
  grid.appendChild(_makeField("ルーティング", routeSel));

  const budgetInput = _modalEl("input", {
    type: "number",
    className: "form-input",
    value: String(budget),
    style: "padding:4px 6px;font-size:11px;"
  });
  budgetInput.setAttribute("min", "1");
  budgetInput.setAttribute("max", "500");
  budgetInput.setAttribute("step", "0.5");
  budgetInput.disabled = isBusy;
  grid.appendChild(_makeField("月額予算上限 USD", budgetInput));

  const labelInput = _modalEl("input", {
    type: "text",
    className: "form-input",
    value: w.label || "",
    style: "padding:4px 6px;font-size:11px;"
  });
  labelInput.setAttribute("maxlength", "80");
  labelInput.disabled = isBusy;
  grid.appendChild(_makeField("表示名 (ラベル)", labelInput));

  const maxCInput = _modalEl("input", {
    type: "number",
    className: "form-input",
    value: String(w.max_containers || 1),
    style: "padding:4px 6px;font-size:11px;"
  });
  maxCInput.setAttribute("min", "1");
  maxCInput.setAttribute("max", "3");
  maxCInput.disabled = isBusy;
  grid.appendChild(_makeField("最大コンテナ数 (1-3)", maxCInput));

  const guildInput = _modalEl("input", {
    type: "text",
    className: "form-input",
    value: w.exclusive_guild_id || "",
    style: "padding:4px 6px;font-size:11px;"
  });
  guildInput.setAttribute("maxlength", "22");
  guildInput.setAttribute("placeholder", "空欄=全体共有");
  guildInput.disabled = isBusy;
  grid.appendChild(_makeField("専用サーバーID", guildInput));

  const tokIdInput = _modalEl("input", {
    type: "text",
    className: "form-input",
    value: "",
    style: "padding:4px 6px;font-size:11px;"
  });
  tokIdInput.setAttribute("autocomplete", "off");
  tokIdInput.setAttribute("placeholder", "変更時のみ ak-...");
  tokIdInput.disabled = isBusy;
  grid.appendChild(_makeField("Token ID 差替 (任意)", tokIdInput));

  const tokSecInput = _modalEl("input", {
    type: "password",
    className: "form-input",
    value: "",
    style: "padding:4px 6px;font-size:11px;"
  });
  tokSecInput.setAttribute("autocomplete", "new-password");
  tokSecInput.setAttribute("placeholder", "変更時のみ as-...");
  tokSecInput.disabled = isBusy;
  grid.appendChild(_makeField("Token Secret 差替 (任意)", tokSecInput));
  editBody.appendChild(grid);

  // 自動復帰チェック + 保存ボタン行
  const footRow = _modalEl("div", {
    style: "display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-top:2px;"
  });
  const enLbl = _modalEl("label", { style: "display:inline-flex;align-items:center;gap:5px;cursor:pointer;" });
  const enChk = _modalEl("input", { type: "checkbox" });
  enChk.checked = w.enabled !== false;
  enChk.disabled = isBusy;
  enLbl.appendChild(enChk);
  enLbl.appendChild(_modalEl("span", { text: "このノードを有効にする" }));
  const arLbl = _modalEl("label", { style: "display:inline-flex;align-items:center;gap:5px;cursor:pointer;" });
  const arChk = _modalEl("input", { type: "checkbox" });
  arChk.checked = Boolean(w.auto_resume_monthly);
  arChk.disabled = isBusy;
  arLbl.appendChild(arChk);
  arLbl.appendChild(_modalEl("span", { text: "翌月1日 (UTC 0:00) に自動復帰" }));
  const bgLbl = _modalEl("label", { style: "display:inline-flex;align-items:center;gap:5px;cursor:pointer;" });
  const bgChk = _modalEl("input", { type: "checkbox" });
  bgChk.checked = Boolean(w.allow_background);
  bgChk.disabled = isBusy;
  bgLbl.appendChild(bgChk);
  bgLbl.appendChild(_modalEl("span", { text: "試聴・事前生成にも使う (課金が増えます)" }));
  const checkCol = _modalEl("div", { style: "display:flex;flex-direction:column;gap:4px;" });
  checkCol.appendChild(enLbl);
  checkCol.appendChild(arLbl);
  checkCol.appendChild(bgLbl);
  let adminChk = null;
  if (_modalIsAdmin) {
    const admLbl = _modalEl("label", { style: "display:inline-flex;align-items:center;gap:5px;cursor:pointer;" });
    adminChk = _modalEl("input", { type: "checkbox" });
    adminChk.checked = Boolean(w.is_admin_worker);
    adminChk.disabled = isBusy;
    admLbl.appendChild(adminChk);
    admLbl.appendChild(_modalEl("span", { text: "管理者ノードとして扱う" }));
    checkCol.appendChild(admLbl);
  }
  footRow.appendChild(checkCol);

  const btnGroup = _modalEl("div", { style: "display:flex;gap:6px;flex-wrap:wrap;" });

  function _collectPatch() {
    const engines = Object.entries(engChecks).filter(([, el]) => el.checked).map(([k]) => k);
    if (engines.length === 0) {
      showToast("少なくとも 1 つのエンジンを選択してください", "error");
      return null;
    }
    const sd = parseInt(sdInput.value, 10);
    if (Number.isNaN(sd) || sd < 20 || sd > 300) {
      showToast("アイドル待機秒は 20〜300 の範囲で指定してください", "error");
      return null;
    }
    const mc = parseInt(maxCInput.value, 10);
    if (Number.isNaN(mc) || mc < 1 || mc > 3) {
      showToast("最大コンテナ数は 1〜3 の範囲で指定してください", "error");
      return null;
    }
    const mb = parseFloat(budgetInput.value);
    if (Number.isNaN(mb) || mb < 1 || mb > 500) {
      showToast("予算上限は 1.0〜500.0 の範囲で指定してください", "error");
      return null;
    }
    const gid = guildInput.value.trim();
    if (gid && !/^[0-9]{15,22}$/.test(gid)) {
      showToast("専用サーバーIDは 15〜22 桁の数字で指定してください", "error");
      return null;
    }
    const lbl = labelInput.value.trim();
    if (!lbl) {
      showToast("表示名を入力してください", "error");
      return null;
    }
    const patch = {
      label: lbl,
      engines,
      gpu_type: gpuSel.value,
      coeiroink_sync_mode: syncSel.value,
      scaledown_seconds: sd,
      max_containers: mc,
      routing_mode: routeSel.value,
      monthly_budget_usd: mb,
      exclusive_guild_id: gid || null,
      enabled: enChk.checked,
      auto_resume_monthly: arChk.checked,
      allow_background: bgChk.checked,
    };
    const newTid = tokIdInput.value.trim();
    const newTsec = tokSecInput.value.trim();
    if (newTid || newTsec) {
      if (!newTid || !newTsec) {
        showToast("トークン差し替え時は Token ID と Secret の両方を入力してください", "error");
        return null;
      }
      patch.token_id = newTid;
      patch.token_secret = newTsec;
    }
    if (adminChk) {
      patch.is_admin_worker = adminChk.checked;
    }
    return patch;
  }

  const saveBtn = _modalEl("button", {
    type: "button",
    className: "btn btn-secondary btn-sm",
    text: "💾 設定を保存",
    style: "padding:4px 10px;font-size:11px;"
  });
  saveBtn.disabled = isBusy;
  saveBtn.addEventListener("click", () => {
    const patch = _collectPatch();
    if (!patch) return;
    _updateModalBudgetAndMode(w.worker_id, patch, scope, saveBtn, false);
  });
  btnGroup.appendChild(saveBtn);

  const saveDeployBtn = _modalEl("button", {
    type: "button",
    className: "btn btn-primary btn-sm",
    text: "🚀 保存して再デプロイ",
    style: "padding:4px 10px;font-size:11px;"
  });
  saveDeployBtn.disabled = isBusy;
  saveDeployBtn.addEventListener("click", () => {
    const patch = _collectPatch();
    if (!patch) return;
    _updateModalBudgetAndMode(w.worker_id, patch, scope, saveDeployBtn, true);
  });
  btnGroup.appendChild(saveDeployBtn);

  footRow.appendChild(btnGroup);
  editBody.appendChild(footRow);
  editBody.appendChild(_modalEl("div", {
    text: "※ エンジン (SHAREVOX の ON/OFF など)・GPU・アイドル待機秒の変更を Modal コンテナへ反映するには再デプロイが必要です。",
    style: "font-size:10px;color:var(--text-dim);"
  }));
  editDetails.appendChild(editBody);
  card.appendChild(editDetails);

  // デプロイログ折りたたみ
  if (w.last_deploy_log) {
    const details = _modalEl("details", { className: "modal-worker-log", style: "margin-top:8px;font-size:11px;" });
    details.appendChild(_modalEl("summary", { text: "デプロイ・同期ログを表示", style: "cursor:pointer;color:var(--text-dim);" }));
    details.appendChild(_modalEl("pre", {
      text: w.last_deploy_log,
      style: "background:#111;padding:8px;border-radius:6px;overflow-x:auto;max-height:200px;color:#cbd5e1;margin:6px 0 0;white-space:pre-wrap;word-break:break-word;"
    }));
    card.appendChild(details);
  }
  return card;
}

function renderModalWorkersList(container, workers, scope, keepPanels) {
  if (!container) return;
  const oldCards = new Map(Array.from(container.children).map(el => [el.dataset.modalWorkerId, el]));
  container.replaceChildren();
  if (!workers || workers.length === 0) {
    container.appendChild(_modalEl("div", {
      text: "登録済みの Modal サーバーレス GPU ワーカーはまだありません。",
      style: "font-size:12px;color:var(--text-dim);padding:6px 2px;"
    }));
    return;
  }
  for (const w of workers) {
    const card = _buildModalWorkerCard(w, scope);
    const busy = String(_isModalBusy(w));
    card.dataset.modalWorkerId = w.worker_id;
    card.dataset.modalBusy = busy;
    const old = keepPanels ? oldCards.get(w.worker_id) : null;
    if (old) {
      // 自動更新で編集中の内容や開いたログが消えないように引き継ぐ
      const oldEdit = old.querySelector(".modal-worker-edit[open]");
      const newEdit = card.querySelector(".modal-worker-edit");
      if (oldEdit && newEdit) {
        if (old.dataset.modalBusy === busy) newEdit.replaceWith(oldEdit);
        else newEdit.open = true;
      }
      const newLog = card.querySelector(".modal-worker-log");
      if (newLog && old.querySelector(".modal-worker-log[open]")) newLog.open = true;
    }
    container.appendChild(card);
  }
}

async function loadModalWorkers(scope, silent) {
  const effScope = scope === "admin" ? "admin" : "volunteer";
  const box = document.getElementById(effScope === "admin" ? "admin-modal-workers-list" : "volunteer-modal-workers-list");
  const hint = document.getElementById("volunteer-modal-login-hint");
  const formWrap = document.getElementById("volunteer-modal-form-wrap");

  if (effScope === "volunteer") {
    if (!window.APP_IS_LOGGED_IN) {
      if (hint) hint.hidden = false;
      if (formWrap) formWrap.hidden = true;
      if (box) box.replaceChildren();
      _stopModalPolling();
      return;
    }
    if (hint) hint.hidden = true;
    if (formWrap) formWrap.hidden = false;
  }
  if (!box) return;
  try {
    const query = effScope === "admin" ? "?all=1" : "";
    const resp = await fetch(`/api/modal/workers${query}`);
    if (!resp.ok) {
      _stopModalPolling();
      if (!silent) {
        box.replaceChildren(_modalEl("div", {
          text: `Modal ワーカー一覧の取得に失敗しました (HTTP ${resp.status})`,
          style: "font-size:12px;color:#ff7878;"
        }));
      }
      return;
    }
    const data = await resp.json();
    _modalIsAdmin = Boolean(data.is_admin);
    const adminWrap = document.getElementById("modal-input-admin-wrap");
    if (adminWrap) adminWrap.hidden = !_modalIsAdmin;
    const workers = data.workers || [];
    renderModalWorkersList(box, workers, effScope, Boolean(silent));
    const hasBusy = workers.some(_isModalBusy);
    _scheduleModalPolling(effScope, hasBusy);
  } catch (e) {
    if (!silent) {
      box.replaceChildren(_modalEl("div", {
        text: `通信エラー: ${e.message}`,
        style: "font-size:12px;color:#ff7878;"
      }));
    }
  }
}

function initModalWorkerControls() {
  const vBtn = document.getElementById("modal-btn-verify");
  if (vBtn && !vBtn.dataset.modalBound) {
    vBtn.dataset.modalBound = "1";
    vBtn.addEventListener("click", verifyModalToken);
  }
  const cBtn = document.getElementById("modal-btn-create");
  if (cBtn && !cBtn.dataset.modalBound) {
    cBtn.dataset.modalBound = "1";
    cBtn.addEventListener("click", createModalWorker);
  }
  const rBtn = document.getElementById("admin-modal-refresh-btn");
  if (rBtn && !rBtn.dataset.modalBound) {
    rBtn.dataset.modalBound = "1";
    rBtn.addEventListener("click", () => loadModalWorkers("admin"));
  }
  const gBtn = document.getElementById("admin-modal-goto-register-btn");
  if (gBtn && !gBtn.dataset.modalBound) {
    gBtn.dataset.modalBound = "1";
    gBtn.addEventListener("click", () => {
      const volBtn = document.getElementById("tab-btn-volunteer");
      if (volBtn) volBtn.click();
      setTimeout(() => {
        document.getElementById("volunteer-modal-section")?.scrollIntoView({ behavior: "smooth" });
      }, 100);
    });
  }
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initModalWorkerControls);
} else {
  initModalWorkerControls();
}
window.loadModalWorkers = loadModalWorkers;


// 「声の共有・カスタム音声」に表示できる項目が1つもないときだけ、理由を表示する
function updateServerVoicesNotice() {
  const notice = document.getElementById("server-voices-unavailable");
  const cards = ["voice-share-policy-card", "custom-voices-card"].map(id => document.getElementById(id));
  if (!notice) return;
  notice.style.display = cards.some(c => c && c.style.display !== "none") ? "none" : "block";
}

// --- マイボイスを「サーバー全員に許可」できるようにするスイッチ (サーバー管理者用) ---

async function loadVoiceSharePolicy() {
  const card = document.getElementById("voice-share-policy-card");
  const toggle = document.getElementById("voice-share-all-toggle");
  if (!card || !toggle) return;
  const guildId = currentGuildId;
  const isAdmin = Boolean(currentGuildPerms.is_admin || (window.APP_USER_DATA && window.APP_USER_DATA.is_admin));
  card.style.display = "none";
  if (!guildId || !isAdmin) return;
  try {
    const res = await fetch(`/api/voice_clone/share_policy?guild_id=${encodeURIComponent(guildId)}`, { credentials: "same-origin" });
    if (!res.ok || guildId !== currentGuildId) return;
    const data = await res.json();
    if (guildId !== currentGuildId || !data.available) return;
    toggle.checked = data.guild_all_enabled;
    toggle.onchange = () => setVoiceShareAll(guildId, toggle);
    card.style.display = "";
  } catch (e) {
    console.debug("Failed to load voice share policy:", e);
  }
}

async function setVoiceShareAll(guildId, toggle) {
  const enabled = toggle.checked;
  toggle.disabled = true;
  try {
    const res = await fetch(`/api/voice_clone/share_policy?guild_id=${encodeURIComponent(guildId)}`, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ guild_all_enabled: enabled }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || "変更できませんでした");
    const suffix = data.reset_users ? `（使っていた${data.reset_users}人は既定の話者に戻りました）` : "";
    showToast((enabled ? "「サーバー全員に許可」を選べるようにしました" : "全員への共有を止めました") + suffix, "success");
    if (typeof window.loadMyVoiceCloneShares === "function") window.loadMyVoiceCloneShares();
    loadVoices();
  } catch (e) {
    toggle.checked = !enabled;
    showToast(e.message, "error");
  } finally {
    toggle.disabled = false;
  }
}

// --- カスタム音声 (サーバー管理者が登録した音声ファイルの声) ---

const CUSTOM_VOICE_RIGHTS_TEXT = {
  upload: "声の本人の許可、または利用権があります。登録者として自分の名前が記録されます。",
  youtube: "声の本人と動画の権利者の許可、または利用権があります。登録者として自分の名前が記録されます。",
};
let customVoiceTensionOptions = [];
let customVoicePreviewButton = null;

async function customVoiceRequest(path, options = {}) {
  const sep = path.includes("?") ? "&" : "?";
  const res = await fetch(`/api/custom_voices${path}${sep}guild_id=${encodeURIComponent(currentGuildId || "")}`, {
    credentials: "same-origin",
    ...options,
  });
  if (res.ok) return res;
  const body = await res.json().catch(() => ({}));
  throw new Error(body.error || "通信に失敗しました。時間をおいて試してください。");
}

function customVoiceJson(method, body) {
  return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
}

async function loadCustomVoices() {
  const card = document.getElementById("custom-voices-card");
  if (!card) return;
  const guildId = currentGuildId;
  const isAdmin = Boolean(currentGuildPerms.is_admin || (window.APP_USER_DATA && window.APP_USER_DATA.is_admin));
  if (!guildId || !isAdmin) {
    card.style.display = "none";
    return;
  }
  try {
    const data = await (await customVoiceRequest("")).json();
    if (guildId !== currentGuildId) return;
    customVoiceTensionOptions = data.tension_options || [];
    const disabled = document.getElementById("custom-voices-disabled");
    disabled.style.display = data.enabled ? "none" : "";
    disabled.textContent = "カスタム音声は OFF です。Bot 管理者が「システム統制 → ボイスクローン」で ON にすると使えます。";
    document.getElementById("custom-voice-form").style.display = data.enabled ? "" : "none";
    document.getElementById("custom-voice-source").style.display = data.youtube_enabled ? "flex" : "none";
    document.getElementById("custom-voice-denoise-field").style.display = data.denoise_available ? "flex" : "none";
    if (!data.denoise_available) document.getElementById("custom-voice-denoise").checked = false;
    if (!data.youtube_enabled) {
      document.querySelector('input[name="custom-voice-source"][value="upload"]').checked = true;
      updateCustomVoiceSource();
    }
    renderCustomVoices(data.voices || [], data.enabled);
    card.style.display = "";
  } catch (e) {
    card.style.display = "none";
    console.debug("Failed to load custom voices:", e);
  }
}

function renderCustomVoices(voices, enabled) {
  const list = document.getElementById("custom-voices-list");
  if (voices.length === 0) {
    const empty = document.createElement("div");
    empty.style.cssText = "font-size:13px;color:var(--text-muted);";
    empty.textContent = enabled ? "まだ登録がありません。" : "";
    list.replaceChildren(empty);
    return;
  }
  list.replaceChildren(...voices.map((v) => buildCustomVoiceRow(v, enabled)));
}

function buildCustomVoiceRow(voice, enabled) {
  const row = document.createElement("div");
  row.style.cssText = "display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between;padding:12px 14px;border:1px solid var(--border-color);border-radius:8px;background:rgba(0,0,0,0.2);";

  const info = document.createElement("div");
  info.style.cssText = "flex:1 1 240px;min-width:0;";
  const name = document.createElement("div");
  name.style.cssText = "font-weight:700;font-size:14px;overflow-wrap:anywhere;";
  name.textContent = voice.name;
  const meta = document.createElement("div");
  meta.style.cssText = "font-size:12px;color:var(--text-muted);margin-top:3px;overflow-wrap:anywhere;";
  const who = voice.created_by_name || (voice.created_by === "0" ? "Bot 管理者" : `ID ${voice.created_by}`);
  meta.textContent = `音声 ${voice.duration_sec}秒・登録者 ${who}・${voice.source_ref}`;
  info.append(name, meta);

  const actions = document.createElement("div");
  actions.style.cssText = "display:flex;flex-wrap:wrap;gap:10px;align-items:center;";

  const listedLabel = document.createElement("label");
  listedLabel.style.cssText = "display:flex;gap:6px;align-items:center;font-size:13px;cursor:pointer;";
  const listed = document.createElement("input");
  listed.type = "checkbox";
  listed.checked = voice.listed;
  listed.disabled = !enabled;
  listed.onchange = () => setCustomVoiceListed(voice, listed);
  listedLabel.append(listed, "話者リストに載せる");

  const tension = document.createElement("select");
  tension.className = "form-input";
  tension.style.cssText = "width:auto;font-size:12px;padding:5px 8px;";
  tension.setAttribute("aria-label", `${voice.name} のテンション`);
  customVoiceTensionOptions.forEach((o) => tension.add(new Option(`テンション: ${o.label}`, o.id)));
  tension.value = voice.tension;
  tension.disabled = !enabled;
  tension.onchange = () => updateCustomVoice(voice, { tension: tension.value }, "テンションを変更しました");

  const preview = document.createElement("button");
  preview.type = "button";
  preview.className = "btn btn-secondary btn-sm";
  preview.textContent = "試聴";
  preview.disabled = !enabled;
  preview.onclick = () => previewCustomVoice(voice, preview);

  const rename = document.createElement("button");
  rename.type = "button";
  rename.className = "btn btn-secondary btn-sm";
  rename.textContent = "名前を変更";
  rename.onclick = () => {
    const next = prompt("新しい名前（30文字まで）", voice.name);
    if (next !== null && next.trim() && next.trim() !== voice.name) {
      updateCustomVoice(voice, { name: next }, "名前を変更しました");
    }
  };

  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "btn btn-danger btn-sm";
  remove.textContent = "削除";
  remove.onclick = () => deleteCustomVoice(voice);

  const copy = document.createElement("button");
  copy.type = "button";
  copy.className = "btn btn-secondary btn-sm";
  copy.textContent = "別のサーバーへコピー";
  copy.disabled = !enabled;
  copy.setAttribute("aria-expanded", "false");
  copy.style.display = customVoiceCopyTargets().length ? "" : "none";
  copy.onclick = () => {
    const open = row.querySelector(".custom-voice-copy");
    if (open) open.remove();
    else row.append(buildCustomVoiceCopyForm(voice, copy));
    copy.setAttribute("aria-expanded", String(!open));
  };

  actions.append(listedLabel, tension, preview, rename, copy, remove);
  row.append(info, actions);
  return row;
}

// 自分が管理者で、Bot が参加している別のサーバー
function customVoiceCopyTargets() {
  const isBotAdmin = Boolean(window.APP_USER_DATA && window.APP_USER_DATA.is_admin);
  return userGuilds.filter((g) => g.id !== currentGuildId && (g.is_admin || isBotAdmin));
}

function buildCustomVoiceCopyForm(voice, toggle) {
  const form = document.createElement("form");
  form.className = "custom-voice-copy";
  form.style.cssText = "flex:1 1 100%;border-top:1px solid var(--border-color);padding-top:12px;font-size:13px;";

  const fields = document.createElement("div");
  fields.style.cssText = "display:flex;flex-wrap:wrap;gap:12px;margin-bottom:10px;";
  const field = (text, input) => {
    const label = document.createElement("label");
    label.style.cssText = "flex:1 1 200px;max-width:320px;";
    const caption = document.createElement("span");
    caption.className = "form-label";
    caption.style.display = "block";
    caption.textContent = text;
    label.append(caption, input);
    fields.append(label);
  };
  const target = document.createElement("select");
  target.className = "form-input";
  customVoiceCopyTargets().forEach((g) => target.add(new Option(g.name, g.id)));
  field("コピー先のサーバー", target);
  const name = document.createElement("input");
  name.type = "text";
  name.className = "form-input";
  name.maxLength = 30;
  name.required = true;
  name.value = voice.name;
  field("コピー先での名前", name);

  const note = document.createElement("div");
  note.style.cssText = "font-size:12px;color:var(--text-muted);line-height:1.6;margin-bottom:10px;";
  note.textContent = (voice.listed ? "コピー先でも、すぐに話者リストに載ります。" : "コピー先でも、話者リストには載りません。")
    + "テンションも同じ設定になります。コピーした後は別々の登録になり、変更や削除はもう一方に影響しません。";

  const rightsLabel = document.createElement("label");
  rightsLabel.style.cssText = "display:flex;gap:8px;align-items:flex-start;line-height:1.6;margin-bottom:12px;cursor:pointer;";
  const rights = document.createElement("input");
  rights.type = "checkbox";
  rights.required = true;
  rights.style.marginTop = "3px";
  const rightsText = document.createElement("span");
  rightsText.textContent = "コピー先のサーバーで使うことについても、声の本人の許可、または利用権があります。登録者として自分の名前が記録されます。";
  rightsLabel.append(rights, rightsText);

  const submit = document.createElement("button");
  submit.type = "submit";
  submit.className = "btn btn-primary btn-sm";
  submit.textContent = "コピーする";

  form.append(fields, note, rightsLabel, submit);
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    submit.disabled = true;
    try {
      await customVoiceRequest(`/${voice.id}/copy`, customVoiceJson("POST", {
        target_guild_id: target.value,
        name: name.value,
        rights_confirmed: rights.checked,
      }));
      showToast(`「${voice.name}」を「${target.selectedOptions[0].textContent}」へコピーしました`, "success");
      form.remove();
      toggle.setAttribute("aria-expanded", "false");
    } catch (e) {
      showToast(e.message, "error");
      submit.disabled = false;
    }
  };
  return form;
}

async function updateCustomVoice(voice, changes, message) {
  try {
    const data = await (await customVoiceRequest(`/${voice.id}`, customVoiceJson("PUT", changes))).json();
    const suffix = data.reset_users ? `（使っていた${data.reset_users}人は既定の話者に戻りました）` : "";
    showToast(message + suffix, "success");
  } catch (e) {
    showToast(e.message, "error");
  }
  await Promise.all([loadCustomVoices(), loadVoices(), loadUserProfile(currentGuildId)]);
}

function setCustomVoiceListed(voice, checkbox) {
  const on = checkbox.checked;
  if (!on && !confirm(`「${voice.name}」を話者リストから外しますか？\n使っている人は既定の話者に戻ります。`)) {
    checkbox.checked = true;
    return;
  }
  updateCustomVoice(voice, { listed: on }, on ? `「${voice.name}」を話者リストに載せました` : `「${voice.name}」を話者リストから外しました`);
}

async function deleteCustomVoice(voice) {
  if (!confirm(`「${voice.name}」を削除しますか？\n元の音声と生成済みの音声も消えます。使っている人は既定の話者に戻ります。元に戻せません。`)) return;
  try {
    await customVoiceRequest(`/${voice.id}`, { method: "DELETE" });
    showToast(`「${voice.name}」を削除しました`, "success");
  } catch (e) {
    showToast(e.message, "error");
  }
  await Promise.all([loadCustomVoices(), loadVoices(), loadUserProfile(currentGuildId)]);
}

async function previewCustomVoice(voice, button) {
  if (customVoicePreviewButton) return;
  customVoicePreviewButton = button;
  button.disabled = true;
  button.textContent = "生成中...";
  try {
    const res = await customVoiceRequest(`/${voice.id}/preview`, { method: "POST" });
    if (res.headers.get("X-TTS-Fallback") === "1") {
      showToast("合成エンジンが使えないため、既定の話者の声で再生しています", "error");
    }
    const url = URL.createObjectURL(await res.blob());
    previewAudio.onended = () => URL.revokeObjectURL(url);
    previewAudio.src = url;
    previewAudio.volume = 0.8;
    await previewAudio.play();
  } catch (e) {
    showToast(e.message, "error");
  } finally {
    customVoicePreviewButton = null;
    button.disabled = false;
    button.textContent = "試聴";
  }
}

function customVoiceSource() {
  return document.querySelector('input[name="custom-voice-source"]:checked')?.value || "upload";
}

function updateCustomVoiceSource() {
  const source = customVoiceSource();
  document.getElementById("custom-voice-upload-fields").style.display = source === "upload" ? "" : "none";
  document.getElementById("custom-voice-youtube-fields").style.display = source === "youtube" ? "" : "none";
  document.getElementById("custom-voice-rights-text").textContent = CUSTOM_VOICE_RIGHTS_TEXT[source];
  document.getElementById("custom-voice-rights").checked = false;
}

// 段階ごとの表示と、棒グラフの位置 (%)。ダウンロード中は取得した割合に合わせて伸ばす
const CUSTOM_VOICE_PROGRESS = {
  waiting: ["順番を待っています", 5],
  info: ["動画の情報を調べています", 15],
  download: ["音声をダウンロードしています", 25],
  denoise: ["BGM・雑音を消しています", 88],
  convert: ["声を取り出しています", 90],
};

// YouTube からの取り込みの進み具合を表示し、止める関数を返す
function startCustomVoiceProgress(progressId) {
  const box = document.getElementById("custom-voice-progress");
  const text = document.getElementById("custom-voice-progress-text");
  const time = document.getElementById("custom-voice-progress-time");
  const bar = document.getElementById("custom-voice-progress-bar");
  const started = Date.now();
  let stopped = false;
  let asking = false;
  const show = (label, position) => {
    if (text.textContent !== label) text.textContent = label;
    bar.style.width = `${position}%`;
  };
  const tick = async () => {
    time.textContent = `（${Math.floor((Date.now() - started) / 1000)}秒経過）`;
    if (asking) return;
    asking = true;
    try {
      const p = await (await customVoiceRequest(`/youtube/progress?id=${progressId}`)).json();
      const [label, position] = CUSTOM_VOICE_PROGRESS[p.stage] || [];
      if (stopped || !label) return;
      const percent = p.stage === "download" ? p.percent : null;
      const retry = p.attempt > 1 ? `（取り直し ${p.attempt}回目）` : "";
      show(label + (percent === null ? "" : ` ${percent}%`) + retry, position + (percent || 0) * 0.6);
    } catch (e) {
      console.debug("Failed to load import progress:", e); // 進み具合が取れなくても取り込みは続ける
    } finally {
      asking = false;
    }
  };
  show("取り込みを始めています", 2);
  box.hidden = false;
  tick();
  const timer = setInterval(tick, 1000);
  return () => {
    stopped = true;
    clearInterval(timer);
    box.hidden = true;
  };
}

async function submitCustomVoice(event) {
  event.preventDefault();
  const form = document.getElementById("custom-voice-form");
  const button = document.getElementById("custom-voice-submit");
  const name = document.getElementById("custom-voice-name").value.trim();
  const rights = document.getElementById("custom-voice-rights").checked;
  const removeNoise = document.getElementById("custom-voice-denoise").checked;
  let path = "";
  let options;
  let progressId = "";
  if (customVoiceSource() === "youtube") {
    path = "/youtube";
    progressId = `${Date.now()}-${Math.random().toString(36).slice(2, 12)}`;
    options = customVoiceJson("POST", {
      name,
      rights_confirmed: rights,
      remove_noise: removeNoise,
      url: document.getElementById("custom-voice-url").value.trim(),
      start: document.getElementById("custom-voice-start").value.trim(),
      end: document.getElementById("custom-voice-end").value.trim(),
      progress_id: progressId,
    });
  } else {
    const file = document.getElementById("custom-voice-file").files[0];
    if (!file) {
      showToast("音声ファイルを選んでください", "error");
      return;
    }
    if (file.size > 50 * 1024 * 1024) {
      showToast("ファイルは50MB以内にしてください", "error");
      return;
    }
    const body = new FormData(); // サーバーは名前と確認を先に検証するため、ファイルは最後に入れる
    body.append("name", name);
    body.append("rights_confirmed", rights ? "1" : "0");
    body.append("remove_noise", removeNoise ? "1" : "0");
    body.append("file", file);
    options = { method: "POST", body };
  }
  button.disabled = true;
  button.textContent = "登録中...";
  const stopProgress = progressId ? startCustomVoiceProgress(progressId) : () => {};
  try {
    const data = await (await customVoiceRequest(path, options)).json();
    form.reset();
    updateCustomVoiceSource();
    showToast(
      data.short
        ? `「${name}」を登録しました。声の部分が${data.voice.duration_sec}秒と短めなので、似にくいかもしれません`
        : `「${name}」を登録しました。試聴してから話者リストに載せてください`,
      "success"
    );
    await loadCustomVoices();
  } catch (e) {
    showToast(e.message, "error");
  } finally {
    stopProgress();
    button.disabled = false;
    button.textContent = "登録する";
  }
}

async function loadCustomVoiceAdminConfig(changes = null) {
  const enabled = document.getElementById("custom-voice-admin-enabled");
  const youtube = document.getElementById("custom-voice-admin-youtube");
  if (!enabled || !youtube || !(window.APP_USER_DATA && window.APP_USER_DATA.is_admin)) return;
  try {
    const res = await fetch("/api/admin/custom_voice/config", {
      credentials: "same-origin",
      ...(changes ? customVoiceJson("POST", changes) : {}),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "設定を変更できませんでした");
    enabled.checked = data.enabled;
    enabled.disabled = false;
    youtube.checked = data.youtube_enabled && data.youtube_available;
    youtube.disabled = !data.enabled || !data.youtube_available;
    if (changes) {
      showToast("カスタム音声の設定を保存しました", "success");
      loadCustomVoices();
      loadVoices();
    }
  } catch (e) {
    if (changes) {
      showToast(e.message, "error");
      loadCustomVoiceAdminConfig();
    }
  }
}

function initCustomVoiceUI() {
  const form = document.getElementById("custom-voice-form");
  if (!form || form.dataset.bound) return;
  form.dataset.bound = "1";
  form.addEventListener("submit", submitCustomVoice);
  document.querySelectorAll('input[name="custom-voice-source"]').forEach((el) => {
    el.addEventListener("change", updateCustomVoiceSource);
  });
  updateCustomVoiceSource();
  document.getElementById("custom-voice-admin-enabled").onchange = (e) => loadCustomVoiceAdminConfig({ enabled: e.target.checked });
  document.getElementById("custom-voice-admin-youtube").onchange = (e) => loadCustomVoiceAdminConfig({ youtube_enabled: e.target.checked });
  loadCustomVoiceAdminConfig();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initCustomVoiceUI);
} else {
  initCustomVoiceUI();
}

// ============================================================
// 本人限定マイボイスクローン & 管理者通報管理 (DOM APIのみ・XSSゼロ)
// ============================================================
(function () {
  let deleteConfirmArmed = false;

  function makeBtn(label, cls, onClick) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = cls;
    b.textContent = label;
    b.addEventListener("click", onClick);
    return b;
  }

  function makeBadge(text, bg, color) {
    const s = document.createElement("span");
    s.className = "badge";
    s.textContent = text;
    s.style.background = bg;
    s.style.color = color;
    s.style.fontSize = "11px";
    return s;
  }

  const VC_REASON_LABELS = {
    accepted: "採用",
    too_short: "短すぎ(<1.5秒)",
    contaminated: "同時発話(重なり)",
    too_quiet: "音量不足",
    clipped: "音割れ",
    low_voiced_ratio: "無音が多い",
    low_snr: "環境ノイズ多い",
    noise_or_se: "ノイズ/SE判定",
    speaker_mismatch: "話者不一致",
    sample_limit_reached: "候補上限(12件)",
    laugh_saved: "笑い声として採用",
    locked_by_other_bot: "他Bot収集中",
    auto_collect_disabled: "自動収集OFF",
    embedding_compare_error: "声紋比較エラー",
    revoked_during_processing: "処理中に撤回",
    crypto_disabled: "暗号鍵無効",
    missing_dek: "暗号鍵欠損",
    no_profile: "未登録",
  };

  function vcReasonLabel(code) {
    const k = String(code || "");
    return VC_REASON_LABELS[k] || k || "不明";
  }

  function vcFmtTime(unixSec) {
    const ts = Number(unixSec || 0);
    if (!ts || ts <= 0) return "-";
    try {
      return new Date(ts * 1000).toLocaleTimeString("ja-JP", { hour12: false });
    } catch (_e) {
      return "-";
    }
  }

  let vcMyProgressTimer = null;
  let vcMyProgressInFlight = false;

  function stopMyVoiceCloneProgressPolling() {
    if (vcMyProgressTimer) {
      clearTimeout(vcMyProgressTimer);
      vcMyProgressTimer = null;
    }
  }

  function scheduleMyVoiceCloneProgressPoll(delayMs) {
    stopMyVoiceCloneProgressPolling();
    if (!isSubtabVisible("my-voice-clone")) return;
    vcMyProgressTimer = setTimeout(() => {
      vcMyProgressTimer = null;
      loadMyVoiceCloneProgress();
    }, delayMs || 5000);
  }

  function renderMyVoiceCloneProgressPanel(data) {
    const panel = document.getElementById("vc-clone-progress-panel");
    if (!panel) return;
    panel.replaceChildren();

    const wrap = document.createElement("div");
    wrap.style.border = "1px solid var(--border-color)";
    wrap.style.borderRadius = "10px";
    wrap.style.padding = "12px";
    wrap.style.background = "rgba(255,255,255,0.02)";
    wrap.style.display = "flex";
    wrap.style.flexDirection = "column";
    wrap.style.gap = "10px";

    // Header: Lamp + Start time
    const head = document.createElement("div");
    head.style.display = "flex";
    head.style.flexWrap = "wrap";
    head.style.justifyContent = "space-between";
    head.style.alignItems = "center";
    head.style.gap = "8px";

    const lampColors = {
      green: { bg: "rgba(46,204,113,0.18)", fg: "#2ecc71", icon: "🟢" },
      yellow: { bg: "rgba(241,196,15,0.18)", fg: "#f1c40f", icon: "🟡" },
      red: { bg: "rgba(231,76,60,0.20)", fg: "#e74c3c", icon: "🔴" },
      gray: { bg: "rgba(149,165,166,0.18)", fg: "#bdc3c7", icon: "⚪" },
    };
    const lc = lampColors[data.lamp] || lampColors.gray;
    const lampBadge = document.createElement("span");
    lampBadge.className = "badge";
    lampBadge.style.background = lc.bg;
    lampBadge.style.color = lc.fg;
    lampBadge.style.fontSize = "11px";
    lampBadge.style.fontWeight = "600";
    lampBadge.textContent = lc.icon + " " + String(data.lamp_text || "-");

    const startedNote = document.createElement("span");
    startedNote.style.fontSize = "11px";
    startedNote.style.color = "var(--text-muted)";
    startedNote.textContent = "集計開始: " + vcFmtTime(data.started_at) + "（Bot起動時刻）";

    head.appendChild(lampBadge);
    head.appendChild(startedNote);
    wrap.appendChild(head);

    // 5-step stepper
    const steps = ["同意", "収集中", "品質確認", "承認待ち", "利用可能"];
    const curIdx = Math.max(0, Math.min(4, Number(data.stage_index || 0)));
    const stepper = document.createElement("div");
    stepper.style.display = "grid";
    stepper.style.gridTemplateColumns = "repeat(5, minmax(0, 1fr))";
    stepper.style.gap = "6px";
    steps.forEach((label, idx) => {
      const sEl = document.createElement("div");
      sEl.style.textAlign = "center";
      sEl.style.fontSize = "11px";
      sEl.style.padding = "5px 4px";
      sEl.style.borderRadius = "6px";
      sEl.style.border = "1px solid var(--border-color)";
      if (idx < curIdx) {
        sEl.style.background = "rgba(46,204,113,0.15)";
        sEl.style.borderColor = "rgba(46,204,113,0.4)";
        sEl.style.color = "#2ecc71";
        sEl.textContent = "✓ " + label;
      } else if (idx === curIdx) {
        sEl.style.background = "rgba(88,101,242,0.22)";
        sEl.style.borderColor = "rgba(88,101,242,0.7)";
        sEl.style.color = "#dbe4ff";
        sEl.style.fontWeight = "700";
        sEl.textContent = "● " + label;
      } else {
        sEl.style.color = "var(--text-muted)";
        sEl.textContent = label;
      }
      stepper.appendChild(sEl);
    });
    wrap.appendChild(stepper);

    // Next action banner
    if (data.next_action) {
      const na = document.createElement("div");
      na.style.fontSize = "12px";
      na.style.padding = "8px 10px";
      na.style.borderRadius = "8px";
      if (data.stage === "pending_approval") {
        na.style.background = "rgba(46,204,113,0.14)";
        na.style.border = "1px solid rgba(46,204,113,0.45)";
        na.style.color = "#d4f7e2";
        na.style.fontWeight = "600";
      } else {
        na.style.background = "rgba(88,101,242,0.10)";
        na.style.border = "1px solid rgba(88,101,242,0.30)";
        na.style.color = "var(--text-primary, #e2e8f0)";
      }
      na.textContent = "次のステップ: " + String(data.next_action);
      wrap.appendChild(na);
    }

    // Progress bars (duration & samples)
    const m = data.metrics || {};
    if (data.enabled && m.status && m.status !== "none" && m.status !== "revoked") {
      const dur = Number(m.total_duration_sec || 0);
      const tDur = Math.max(1, Number(m.target_total_sec || 5));
      const cnt = Number(m.sample_count || 0);
      const tCnt = Math.max(1, Number(m.target_min_samples || 2));
      const bestQ = Number(m.best_quality_score || 0);
      const tQ = Number(m.target_min_quality || 0.5);

      const barRow = document.createElement("div");
      barRow.style.display = "grid";
      barRow.style.gridTemplateColumns = "repeat(auto-fit, minmax(160px, 1fr))";
      barRow.style.gap = "8px";

      const makeMeter = (titleText, ratio, labelText) => {
        const box = document.createElement("div");
        const top = document.createElement("div");
        top.style.display = "flex";
        top.style.justifyContent = "space-between";
        top.style.fontSize = "11px";
        top.style.color = "var(--text-muted)";
        top.style.marginBottom = "3px";
        const t = document.createElement("span");
        t.textContent = titleText;
        const v = document.createElement("span");
        v.textContent = labelText;
        top.appendChild(t);
        top.appendChild(v);
        const track = document.createElement("div");
        track.style.height = "6px";
        track.style.borderRadius = "999px";
        track.style.background = "rgba(255,255,255,0.08)";
        track.style.overflow = "hidden";
        const fill = document.createElement("div");
        const pct = Math.max(0, Math.min(100, Math.round(ratio * 100)));
        fill.style.width = String(pct) + "%";
        fill.style.height = "100%";
        fill.style.background = pct >= 100 ? "#2ecc71" : "#5865f2";
        track.appendChild(fill);
        box.appendChild(top);
        box.appendChild(track);
        return box;
      };

      barRow.appendChild(makeMeter("合計採用秒数", dur / tDur, dur.toFixed(1) + " / " + tDur.toFixed(1) + " 秒"));
      barRow.appendChild(makeMeter("採用件数", cnt / tCnt, String(cnt) + " / " + String(tCnt) + " 件（上限" + String(m.max_samples || 12) + "）"));
      barRow.appendChild(makeMeter("最良品質スコア", bestQ / Math.max(0.01, tQ), bestQ.toFixed(2) + " / " + tQ.toFixed(2)));
      wrap.appendChild(barRow);
    }

    // Diagnostics checklist chips
    const diags = Array.isArray(data.diagnostics) ? data.diagnostics : [];
    if (diags.length > 0) {
      const diagWrap = document.createElement("div");
      diagWrap.style.display = "flex";
      diagWrap.style.flexWrap = "wrap";
      diagWrap.style.gap = "6px";
      diags.forEach((d) => {
        const chip = document.createElement("span");
        chip.style.fontSize = "11px";
        chip.style.padding = "3px 8px";
        chip.style.borderRadius = "999px";
        chip.style.border = "1px solid " + (d.ok ? "rgba(46,204,113,0.4)" : "rgba(241,196,15,0.4)");
        chip.style.background = d.ok ? "rgba(46,204,113,0.10)" : "rgba(241,196,15,0.08)";
        chip.style.color = d.ok ? "#7ef2ad" : "#f7dc6f";
        chip.textContent = (d.ok ? "✓ " : "△ ") + String(d.label || "") + ": " + String(d.detail || "");
        diagWrap.appendChild(chip);
      });
      wrap.appendChild(diagWrap);
    }

    // Reason counts chips
    const rc = m.reason_counts || {};
    const rcEntries = Object.entries(rc).sort((a, b) => Number(b[1]) - Number(a[1]));
    if (rcEntries.length > 0) {
      const rcRow = document.createElement("div");
      rcRow.style.display = "flex";
      rcRow.style.flexWrap = "wrap";
      rcRow.style.alignItems = "center";
      rcRow.style.gap = "6px";
      const rcTitle = document.createElement("span");
      rcTitle.style.fontSize = "11px";
      rcTitle.style.color = "var(--text-muted)";
      rcTitle.textContent = "判定内訳:";
      rcRow.appendChild(rcTitle);
      rcEntries.forEach(([code, count]) => {
        const chip = document.createElement("span");
        chip.style.fontSize = "11px";
        chip.style.padding = "2px 7px";
        chip.style.borderRadius = "6px";
        chip.style.border = "1px solid var(--border-color)";
        chip.style.color = code === "accepted" ? "#2ecc71" : "var(--text-muted)";
        chip.textContent = vcReasonLabel(code) + " " + String(count);
        rcRow.appendChild(chip);
      });
      wrap.appendChild(rcRow);
    }

    // Recent events collapsible
    const evs = Array.isArray(data.recent_events) ? data.recent_events : [];
    if (evs.length > 0) {
      const det = document.createElement("details");
      const sum = document.createElement("summary");
      sum.style.fontSize = "11px";
      sum.style.color = "var(--text-muted)";
      sum.style.cursor = "pointer";
      sum.textContent = "直近の判定履歴（最新 " + String(Math.min(8, evs.length)) + " 件 / 発話本文・音声は非記録）";
      det.appendChild(sum);
      const evList = document.createElement("div");
      evList.style.marginTop = "6px";
      evList.style.display = "flex";
      evList.style.flexDirection = "column";
      evList.style.gap = "4px";
      evs.slice(0, 8).forEach((ev) => {
        const row = document.createElement("div");
        row.style.fontSize = "11px";
        row.style.color = ev.accepted ? "#7ef2ad" : "var(--text-muted)";
        const qTxt = ev.quality_score != null ? " / 品質" + Number(ev.quality_score).toFixed(2) : "";
        const simTxt = ev.similarity_bucket ? " / 一致度:" + String(ev.similarity_bucket) : "";
        row.textContent =
          "[" + vcFmtTime(ev.ts) + "] " +
          (ev.accepted ? "✓ 採用" : "× " + vcReasonLabel(ev.reason)) +
          " (" + Number(ev.duration_sec || 0).toFixed(1) + "s" + qTxt + simTxt + ")";
        evList.appendChild(row);
      });
      det.appendChild(evList);
      wrap.appendChild(det);
    }

    panel.appendChild(wrap);
  }

  async function loadMyVoiceCloneProgress() {
    const panel = document.getElementById("vc-clone-progress-panel");
    if (!panel || vcMyProgressInFlight) return;
    vcMyProgressInFlight = true;
    try {
      const r = await fetch("/api/me/voice_clone/progress", { credentials: "same-origin" });
      if (!r.ok) {
        stopMyVoiceCloneProgressPolling();
        return;
      }
      const data = await r.json();
      renderMyVoiceCloneProgressPanel(data);
      if (data.enabled && (data.stage === "collecting" || data.stage === "pending_approval")) {
        scheduleMyVoiceCloneProgressPoll(5000);
      } else {
        stopMyVoiceCloneProgressPolling();
      }
    } catch (_e) {
      stopMyVoiceCloneProgressPolling();
    } finally {
      vcMyProgressInFlight = false;
    }
  }

  // いま選んでいる話者に関係なく、マイボイスが使える状態なら共有設定を表示する
  let shareRequestSeq = 0;

  async function loadMyVoiceCloneShares() {
    const panel = document.getElementById("vc-clone-share-panel");
    if (!panel) return;
    const seq = ++shareRequestSeq;
    if (!currentGuildId) {
      panel.replaceChildren(); // サーバーが決まると switchGuild から読み直す
      return;
    }
    try {
      const r = await fetch("/api/me/voice_clone/shares?guild_id=" + encodeURIComponent(String(currentGuildId)), { credentials: "same-origin" });
      if (seq !== shareRequestSeq) return;
      if (!r.ok) {
        panel.replaceChildren();
        return;
      }
      const data = await r.json();
      if (seq !== shareRequestSeq) return;
      if (!data.usable) {
        panel.replaceChildren();
        return;
      }
      const wrap = document.createElement("div");
      wrap.style.border = "1px solid var(--border-color)";
      wrap.style.borderRadius = "10px";
      wrap.style.padding = "12px";
      wrap.style.display = "flex";
      wrap.style.flexDirection = "column";
      wrap.style.gap = "8px";

      const title = document.createElement("div");
      title.style.fontWeight = "600";
      title.style.fontSize = "12px";
      title.textContent = "🤝 他メンバーへの共有許可（既定は本人のみ）";
      wrap.appendChild(title);

      const pol = data.guild_policy || {};
      const modeRow = document.createElement("div");
      modeRow.style.display = "flex";
      modeRow.style.flexWrap = "wrap";
      modeRow.style.gap = "8px";
      modeRow.style.alignItems = "center";

      const modeSel = document.createElement("select");
      modeSel.className = "form-input";
      modeSel.style.width = "auto";
      modeSel.style.fontSize = "12px";
      modeSel.style.padding = "4px 8px";
      [
        ["private", "本人のみ（既定）", true],
        ["guild_allowlist", "指定ユーザーに許可" + (pol.allowlist_enabled === false ? "（管理者禁止中）" : ""), pol.allowlist_enabled !== false],
        ["guild_all", "サーバー全員に許可" + (pol.guild_all_enabled ? "" : "（管理者許可が必要）"), Boolean(pol.guild_all_enabled)],
      ].forEach(([val, lbl, enabledOpt]) => {
        const opt = document.createElement("option");
        opt.value = val;
        opt.textContent = lbl;
        opt.disabled = !enabledOpt;
        if ((data.share_mode || "private") === val) opt.selected = true;
        modeSel.appendChild(opt);
      });

      const idInput = document.createElement("input");
      idInput.type = "text";
      idInput.className = "form-input";
      idInput.placeholder = "許可ユーザーID（カンマ区切り）";
      idInput.style.width = "220px";
      idInput.style.fontSize = "12px";
      idInput.style.padding = "4px 8px";
      const existingIds = (data.shares || []).map((s) => String(s.grantee_user_id)).filter((x) => x !== "0");
      idInput.value = existingIds.join(",");
      const syncIdInput = () => { idInput.style.display = modeSel.value === "guild_allowlist" ? "" : "none"; };
      modeSel.addEventListener("change", syncIdInput);
      syncIdInput();

      const consentLbl = document.createElement("label");
      consentLbl.style.display = "flex";
      consentLbl.style.alignItems = "center";
      consentLbl.style.gap = "4px";
      consentLbl.style.fontSize = "11px";
      const consentChk = document.createElement("input");
      consentChk.type = "checkbox";
      consentLbl.appendChild(consentChk);
      const consentTxt = document.createElement("span");
      consentTxt.textContent = "共有の追加同意（発言者名は既定話者で明示されます）";
      consentLbl.appendChild(consentTxt);

      modeRow.appendChild(modeSel);
      modeRow.appendChild(idInput);
      modeRow.appendChild(makeBtn("共有設定を保存", "btn btn-secondary btn-sm", async () => {
        const res = await fetch("/api/me/voice_clone/shares", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            guild_id: String(currentGuildId),
            mode: modeSel.value,
            grantee_ids: idInput.value.trim(),
            share_consent_accepted: modeSel.value === "private" ? true : consentChk.checked,
          }),
        });
        const body = await res.json().catch(() => ({}));
        if (res.ok) {
          showToast("共有設定を保存しました", "success");
          loadMyVoiceCloneShares();
        } else {
          showToast(body.error || "共有設定の保存に失敗しました", "error");
        }
      }));
      wrap.appendChild(modeRow);
      wrap.appendChild(consentLbl);
      if (!pol.guild_all_enabled) {
        const allNote = document.createElement("div");
        allNote.style.fontSize = "11px";
        allNote.style.color = "var(--text-muted)";
        allNote.textContent = "「サーバー全員に許可」は、サーバー管理者が「サーバー管理 → ボット設定」の「マイボイスの共有」で ON にすると使えます。";
        wrap.appendChild(allNote);
      }

      // 全体設定 (システム統制 → ボイスクローン) が ON のときだけ、自分の声の同意を選べる
      if (data.cloud_available) {
        const cloudLbl = document.createElement("label");
        cloudLbl.style.display = "flex";
        cloudLbl.style.alignItems = "center";
        cloudLbl.style.gap = "4px";
        cloudLbl.style.fontSize = "11px";
        const cloudChk = document.createElement("input");
        cloudChk.type = "checkbox";
        cloudChk.checked = Boolean(data.cloud_inference_allowed);
        cloudChk.addEventListener("change", async () => {
          const cr = await fetch("/api/me/voice_clone/cloud_consent", {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ allowed: cloudChk.checked }),
          });
          const body = await cr.json().catch(() => ({}));
          showToast(cr.ok ? "クラウドでの合成の設定を保存しました" : (body.error || "保存に失敗しました"), cr.ok ? "success" : "error");
          loadMyVoiceCloneShares();
        });
        cloudLbl.appendChild(cloudChk);
        cloudLbl.appendChild(document.createTextNode("自宅の GPU が使えないとき、自分の声をクラウド（Modal）で合成してよい"));
        wrap.appendChild(cloudLbl);
      }

      const shares = Array.isArray(data.shares) ? data.shares : [];
      if (shares.length > 0) {
        const sList = document.createElement("div");
        sList.style.display = "flex";
        sList.style.flexWrap = "wrap";
        sList.style.gap = "6px";
        shares.forEach((sh) => {
          const gLbl = String(sh.grantee_user_id) === "0" ? "サーバー全員" : "ID:" + String(sh.grantee_user_id);
          sList.appendChild(makeBtn("取消: " + gLbl, "btn btn-danger btn-sm", async () => {
            const dr = await fetch(
              "/api/me/voice_clone/shares/" + encodeURIComponent(String(sh.guild_id)) + "/" + encodeURIComponent(String(sh.grantee_user_id)),
              { method: "DELETE", credentials: "same-origin" }
            );
            if (dr.ok) {
              showToast(gLbl + " の共有を即時取り消しました", "success");
              loadMyVoiceCloneShares();
            }
          }));
        });
        wrap.appendChild(sList);
      }

      const audits = Array.isArray(data.audit) ? data.audit : [];
      if (audits.length > 0) {
        const aTxt = document.createElement("div");
        aTxt.style.fontSize = "11px";
        aTxt.style.color = "var(--text-muted)";
        aTxt.textContent = "利用履歴（本文非記録）: " + audits.slice(0, 5).map((a) => String(a.day) + " ID:" + String(a.grantee_user_id) + " " + String(a.count) + "回").join(" / ");
        wrap.appendChild(aTxt);
      }

      panel.replaceChildren(wrap);
    } catch (_e) {
      // ignore
    }
  }

  function vcEngineState(p) {
    const h = p.health || {};
    if (p.sleeping) return { text: "待機中（使うときに起動）", bg: "rgba(52,152,219,0.20)", color: "#5dade2" };
    if (!p.running) return { text: "停止中", bg: "rgba(149,165,166,0.22)", color: "#95a5a6" };
    if (p.budget_paused) return { text: "予算上限で停止中", bg: "rgba(241,196,15,0.18)", color: "#f1c40f" };
    if (p.kind === "modal") return { text: "使うときに起動", bg: "rgba(52,152,219,0.20)", color: "#5dade2" };
    if (p.stale) return { text: "Worker から連絡なし", bg: "rgba(231,76,60,0.2)", color: "#e74c3c" };
    if (p.starting) return { text: "起動中", bg: "rgba(241,196,15,0.18)", color: "#f1c40f" };
    if (!h.available) return { text: "応答なし", bg: "rgba(231,76,60,0.2)", color: "#e74c3c" };
    if (p.in_backoff) return { text: "失敗のため休止中", bg: "rgba(241,196,15,0.18)", color: "#f1c40f" };
    if (h.model_loaded === false) return { text: "稼働中（モデル未読み込み）", bg: "rgba(241,196,15,0.18)", color: "#f1c40f" };
    return { text: "稼働中", bg: "rgba(46,204,113,0.18)", color: "#2ecc71" };
  }

  function vcEngineDetails(p) {
    const h = p.health || {};
    const models = { irodori: "Irodori-TTS", chatterbox: "Chatterbox" };
    const kinds = { lan_gpu: "GPU", lan_cpu: "CPU（40 文字以内）", modal: "Modal " + String(p.gpu_type || "") };
    const parts = [kinds[p.kind] || String(p.kind)];
    if (!p.running) return parts;
    if (h.engine_model) parts.push(models[h.engine_model] || String(h.engine_model));
    if (p.measured) parts.push("合成 平均 " + (Number(p.ewma_ms || 0) / 1000).toFixed(2) + " 秒");
    parts.push("処理中 " + String(p.active || 0) + " 件" + (p.waiting ? "・待ち " + String(p.waiting) + " 件" : ""));
    if (p.image_tag) parts.push(String(p.image_tag).split(":").pop());
    return parts;
  }

  function renderAdminPoolStatus(pool) {
    const box = document.getElementById("vc-admin-pool-status");
    if (!box) return;
    box.replaceChildren();
    const wrap = document.createElement("div");
    wrap.style.border = "1px solid var(--border-color)";
    wrap.style.borderRadius = "8px";
    wrap.style.padding = "10px 12px";
    wrap.style.fontSize = "12px";
    wrap.style.display = "flex";
    wrap.style.flexDirection = "column";
    wrap.style.gap = "6px";

    const head = document.createElement("div");
    head.style.display = "flex";
    head.style.justifyContent = "space-between";
    head.style.alignItems = "center";
    head.style.flexWrap = "wrap";
    head.style.gap = "8px";
    const t = document.createElement("span");
    t.style.fontWeight = "600";
    t.textContent = "登録中のエンジン（" + String((pool || []).length) + " 台）";
    head.appendChild(t);
    head.appendChild(makeBtn("🚨 全共有を緊急停止", "btn btn-danger btn-sm", async () => {
      const r = await fetch("/api/admin/voice_clone/emergency_stop_sharing", { method: "POST", credentials: "same-origin" });
      if (r.ok) {
        showToast("全共有を即時解除し、他者の設定をリセットしました", "success");
        loadAdminVoiceCloneOverview();
      }
    }));
    wrap.appendChild(head);

    if (!pool || pool.length === 0) {
      const empty = document.createElement("div");
      empty.style.fontSize = "11px";
      empty.style.color = "var(--text-muted)";
      empty.textContent = "登録中のエンジンはありません。② の「デプロイ」で起動すると、自動で登録されます。";
      wrap.appendChild(empty);
    } else {
      pool.forEach((p) => {
        const st = vcEngineState(p);
        const line = document.createElement("div");
        line.style.display = "flex";
        line.style.flexWrap = "wrap";
        line.style.alignItems = "center";
        line.style.gap = "4px 10px";
        line.appendChild(makeBadge(st.text, st.bg, st.color));
        const name = document.createElement("strong");
        name.textContent = String(p.label || p.node_id);
        line.appendChild(name);
        const meta = document.createElement("span");
        meta.style.fontSize = "11px";
        meta.style.color = "var(--text-muted)";
        meta.textContent = vcEngineDetails(p).join(" ・ ");
        line.appendChild(meta);
        wrap.appendChild(line);
      });
    }
    box.appendChild(wrap);
  }

  function renderAdminCollectorSummary(collector) {
    const box = document.getElementById("vc-admin-collector-summary");
    if (!box) return;
    box.replaceChildren();
    if (!collector) return;

    const wrap = document.createElement("div");
    wrap.style.border = "1px solid var(--border-color)";
    wrap.style.borderRadius = "8px";
    wrap.style.padding = "10px 12px";
    wrap.style.fontSize = "12px";
    wrap.style.display = "flex";
    wrap.style.flexDirection = "column";
    wrap.style.gap = "6px";

    const line = document.createElement("div");
    line.style.fontWeight = "600";
    line.textContent =
      "収集コレクタ稼働状況: 稼働VC " + String(collector.active_guilds || 0) +
      " / 対象ユーザー " + String(collector.eligible_users_count || 0) +
      "（集計開始: " + vcFmtTime(collector.started_at) + "・Bot起動時刻）";
    wrap.appendChild(line);

    const rc = collector.global_reason_counts || {};
    const entries = Object.entries(rc).sort((a, b) => Number(b[1]) - Number(a[1]));
    const row = document.createElement("div");
    row.style.display = "flex";
    row.style.flexWrap = "wrap";
    row.style.gap = "6px";
    if (entries.length === 0) {
      const none = document.createElement("span");
      none.style.fontSize = "11px";
      none.style.color = "var(--text-muted)";
      none.textContent = "起動後の判定イベントはまだありません。";
      row.appendChild(none);
    } else {
      entries.forEach(([code, cnt]) => {
        const chip = document.createElement("span");
        chip.style.fontSize = "11px";
        chip.style.padding = "2px 7px";
        chip.style.borderRadius = "6px";
        chip.style.border = "1px solid var(--border-color)";
        chip.style.color = code === "accepted" ? "#2ecc71" : "var(--text-muted)";
        chip.textContent = vcReasonLabel(code) + " " + String(cnt);
        row.appendChild(chip);
      });
    }
    wrap.appendChild(row);
    box.appendChild(wrap);
  }

  async function loadMyVoiceClone() {
    const card = document.getElementById("my-voice-clone-card");
    const badge = document.getElementById("vc-clone-status-badge");
    const summary = document.getElementById("vc-clone-summary-text");
    const actions = document.getElementById("vc-clone-actions");
    const list = document.getElementById("vc-clone-candidates-list");
    if (!card || !badge || !summary || !actions || !list) return;

    try {
      const resp = await fetch("/api/me/voice_clone", { credentials: "same-origin" });
      if (!resp.ok) {
        badge.textContent = "未ログイン";
        actions.replaceChildren();
        list.replaceChildren();
        return;
      }
      const data = await resp.json();
      actions.replaceChildren();
      list.replaceChildren();

      if (!data.enabled) {
        badge.textContent = "無効";
        badge.style.background = "rgba(149,165,166,0.25)";
        badge.style.color = "#bdc3c7";
        summary.textContent = "管理者が VOICE_CLONE_DATA_KEY を設定すると利用できます（現在は安全のため無効）。";
        return;
      }

      const prof = data.profile || {};
      const st = prof.status || "none";
      const labelMap = {
        none: "未登録",
        collecting: "収集中",
        pending_approval: "承認待ち",
        active: "有効 (合成音声)",
        revoked: "削除・撤回済み",
      };
      badge.textContent = labelMap[st] || st;
      badge.style.background = st === "active" ? "rgba(46,204,113,0.25)" : "rgba(88,101,242,0.25)";
      badge.style.color = st === "active" ? "#2ecc71" : "#99aab5";
      summary.textContent =
        "状態: " + (labelMap[st] || st) +
        " | 候補: " + String((data.samples || []).filter((s) => !s.is_laugh).length) + "件" +
        " | セッション一致: " + String(prof.session_match_count || 0) +
        " | 自動収集: " + (prof.auto_collect_enabled ? "ON" : "OFF") +
        " | 笑い声: " + (prof.laugh_enabled ? "ON" : "OFF");

      if (st === "none" || st === "revoked") {
        actions.appendChild(makeBtn("同意して開始", "btn btn-primary btn-sm", async () => {
          const r = await fetch("/api/me/voice_clone/consent", {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ auto_collect_enabled: true }),
          });
          if (r.ok) {
            showToast("ボイスクローン利用に同意しました", "success");
          } else {
            const err = await r.json().catch(() => ({}));
            showToast(err.error || "同意登録に失敗しました", "error");
          }
          loadMyVoiceClone();
        }));
      } else {
        const nextAuto = !prof.auto_collect_enabled;
        actions.appendChild(makeBtn(nextAuto ? "自動収集をON" : "自動収集をOFF", "btn btn-secondary btn-sm", async () => {
          const r = await fetch("/api/me/voice_clone/autocollect", {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled: nextAuto }),
          });
          if (r.ok) {
            showToast(nextAuto ? "自動収集をONにしました" : "自動収集をOFFにしました", "success");
          } else {
            const err = await r.json().catch(() => ({}));
            showToast(err.error || "更新に失敗しました", "error");
          }
          loadMyVoiceClone();
        }));

        const nextLaugh = !prof.laugh_enabled;
        actions.appendChild(makeBtn(nextLaugh ? "笑い声をON" : "笑い声をOFF", "btn btn-secondary btn-sm", async () => {
          const r = await fetch("/api/me/voice_clone/laugh", {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled: nextLaugh }),
          });
          const res = await r.json().catch(() => ({}));
          if (r.ok) {
            showToast(nextLaugh
              ? "「笑」「w」を笑い声で読み上げます"
              : "笑い声をOFFにしました（収集済み " + String(res.deleted_samples || 0) + "件を削除）", "success");
          } else {
            showToast(res.error || "更新に失敗しました", "error");
          }
          loadMyVoiceClone();
        }));

        if (st === "active" && prof.user_id) {
          actions.appendChild(makeBtn("★ このサーバーのデフォルト声に設定", "btn btn-primary btn-sm", async () => {
            const r = await fetch("/api/me/voice", {
              method: "POST",
              credentials: "same-origin",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                speaker_id: "clone:" + String(prof.user_id),
                pitch: currentVoiceSettings ? (currentVoiceSettings.pitch || "0%") : "0%",
                speed: currentVoiceSettings ? (currentVoiceSettings.speed || 1.0) : 1.0,
                volume: currentVoiceSettings ? currentVoiceSettings.volume : 0.8,
                guild_id: currentGuildId || null,
              }),
            });
            const data = await r.json().catch(() => ({}));
            if (r.ok) {
              if (data.voice) {
                currentVoiceSettings = data.voice;
                currentSelectedSpeakerId = data.voice.speaker_id;
              }
              showToast("このサーバーのデフォルト声をマイボイスに設定しました", "success");
              if (typeof loadVoices === "function") loadVoices();
            } else {
              showToast(data.error || "声質設定に失敗しました", "error");
            }
            loadMyVoiceClone();
          }));
        }

        if (st === "pending_approval") {
          actions.appendChild(makeBtn("マイボイスを有効化", "btn btn-primary btn-sm", async () => {
            const r = await fetch("/api/me/voice_clone/approve", {
              method: "POST",
              credentials: "same-origin",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ use_now: true, guild_id: currentGuildId || null }),
            });
            const data = await r.json().catch(() => ({}));
            if (r.ok) {
              if (data.voice) {
                currentVoiceSettings = data.voice;
                currentSelectedSpeakerId = data.voice.speaker_id;
              }
              showToast("マイボイス (合成音声) を有効化し、このサーバーの声に設定しました", "success");
              if (typeof loadVoices === "function") loadVoices();
            } else {
              showToast(data.error || "有効化に失敗しました", "error");
            }
            loadMyVoiceClone();
          }));
        }

        const delLabel = deleteConfirmArmed ? "本当に全削除する（再クリック）" : "同意撤回・全削除";
        actions.appendChild(makeBtn(delLabel, "btn btn-danger btn-sm", async () => {
          if (!deleteConfirmArmed) {
            deleteConfirmArmed = true;
            showToast("確認のためもう一度「本当に全削除する」を押してください", "info");
            loadMyVoiceClone();
            return;
          }
          deleteConfirmArmed = false;
          const r = await fetch("/api/me/voice_clone", {
            method: "DELETE",
            credentials: "same-origin",
          });
          if (r.ok) {
            showToast("全ボイスクローンデータを即時完全削除しました", "success");
            if (typeof loadVoices === "function") loadVoices();
          } else {
            const err = await r.json().catch(() => ({}));
            showToast(err.error || "削除に失敗しました", "error");
          }
          loadMyVoiceClone();
        }));
      }

      const samples = Array.isArray(data.samples) ? data.samples : [];
      const compositeSamples = samples.filter((s) => Boolean(s.is_composite));
      const laughSamples = samples.filter((s) => Boolean(s.is_laugh));
      const singleSamples = samples.filter((s) => !s.is_composite && !s.is_laugh);
      const selectedForMerge = new Set();

      if (prof && (prof.status === "collecting" || prof.status === "pending_approval" || prof.status === "active")) {
        const toolbar = document.createElement("div");
        toolbar.style.display = "flex";
        toolbar.style.flexWrap = "wrap";
        toolbar.style.alignItems = "center";
        toolbar.style.gap = "8px";
        toolbar.style.marginBottom = "8px";

        toolbar.appendChild(makeBtn("✨ 自動結合を再生成（語彙被り回避）", "btn btn-secondary btn-sm", async () => {
          const r = await fetch("/api/me/voice_clone/composite/rebuild", {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({}),
          });
          const res = await r.json().catch(() => ({}));
          if (r.ok) {
            if (res.created) {
              showToast("自動結合候補 #" + String(res.sample_id) + " (" + String(res.duration_sec) + "s) を生成しました", "success");
            } else if (res.already_latest) {
              showToast("現在の単体サンプルに対する最新の自動結合候補は既に作成済みです", "info");
            } else {
              showToast("結合に必要な多様な単体サンプル（合計8秒以上）がまだ不足しています", "info");
            }
            loadMyVoiceClone();
          } else {
            showToast(res.error || "自動結合の生成に失敗しました", "error");
          }
        }));

        toolbar.appendChild(makeBtn("🧩 選択サンプルを結合（2〜4件）", "btn btn-secondary btn-sm", async () => {
          const ids = Array.from(selectedForMerge);
          if (ids.length < 2 || ids.length > 4) {
            showToast("下の単体サンプルから 2〜4 件チェックしてください", "info");
            return;
          }
          const r = await fetch("/api/me/voice_clone/composite/rebuild", {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ sample_ids: ids }),
          });
          const res = await r.json().catch(() => ({}));
          if (r.ok && res.created) {
            showToast("手動結合候補 #" + String(res.sample_id) + " (" + String(res.duration_sec) + "s) を生成しました", "success");
            loadMyVoiceClone();
          } else {
            showToast(res.error || "手動結合に失敗しました", "error");
          }
        }));

        if (prof.has_newer_composite_candidate) {
          const notice = document.createElement("span");
          notice.style.fontSize = "12px";
          notice.style.padding = "3px 8px";
          notice.style.borderRadius = "999px";
          notice.style.background = "rgba(34, 197, 94, 0.16)";
          notice.style.color = "#4ade80";
          notice.style.border = "1px solid rgba(34, 197, 94, 0.4)";
          notice.textContent = "✨ 新しい結合候補があります";
          toolbar.appendChild(notice);
        }
        list.appendChild(toolbar);
      }

      const renderSampleRow = (s, allowCheck) => {
        const row = document.createElement("div");
        row.style.display = "flex";
        row.style.flexWrap = "wrap";
        row.style.alignItems = "center";
        row.style.justifyContent = "space-between";
        row.style.gap = "8px";
        row.style.padding = "8px 10px";
        row.style.borderRadius = "8px";
        row.style.border = s.is_active_reference ? "1px solid #4ade80" : "1px solid var(--border-color)";

        const left = document.createElement("div");
        left.style.display = "flex";
        left.style.alignItems = "flex-start";
        left.style.gap = "8px";
        left.style.flex = "1";
        left.style.minWidth = "220px";

        if (allowCheck) {
          const chk = document.createElement("input");
          chk.type = "checkbox";
          chk.style.marginTop = "3px";
          chk.addEventListener("change", () => {
            if (chk.checked) {
              if (selectedForMerge.size >= 4) {
                chk.checked = false;
                showToast("手動結合は最大 4 件まで選択できます", "info");
                return;
              }
              selectedForMerge.add(s.id);
            } else {
              selectedForMerge.delete(s.id);
            }
          });
          left.appendChild(chk);
        }

        const infoWrap = document.createElement("div");
        infoWrap.style.display = "flex";
        infoWrap.style.flexDirection = "column";
        infoWrap.style.gap = "3px";

        const metaLine = document.createElement("div");
        metaLine.style.fontSize = "12px";
        const typeLabelMap = {
          auto_composite: "自動結合",
          manual_composite: "手動結合",
          auto_vc: "自動収集",
          enroll: "手動録音",
          laugh: "笑い声",
        };
        const laughStyleMap = { breathy: "息まじり", giggle: "高めのクスクス", hearty: "大笑い", chuckle: "軽い笑い" };
        const tLabel = typeLabelMap[s.source_type] || String(s.source_type || "-");
        const srcIds = Array.isArray(s.composite_source_ids) ? s.composite_source_ids : [];
        let lineText =
          "ID #" + String(s.id) + " [" + tLabel + "] " +
          String(Number(s.duration_sec || 0).toFixed(1)) + "s | 品質: " +
          String(s.quality_score ?? "-") + " | 類似度: " +
          String(s.ecapa_similarity ?? "-");
        if (s.is_laugh && laughStyleMap[s.style]) {
          lineText += " | 種類: " + laughStyleMap[s.style];
        }
        if (srcIds.length > 0) {
          lineText += " | 結合元: " + srcIds.map((id) => "#" + String(id)).join(" + ");
        }
        metaLine.textContent = lineText;
        if (s.is_active_reference) {
          const badgeEl = document.createElement("span");
          badgeEl.textContent = " ★ 現在適用中";
          badgeEl.style.color = "#4ade80";
          badgeEl.style.fontWeight = "600";
          metaLine.appendChild(badgeEl);
        }
        infoWrap.appendChild(metaLine);

        if (s.transcript) {
          const txtEl = document.createElement("div");
          txtEl.style.fontSize = "11px";
          txtEl.style.opacity = "0.8";
          txtEl.textContent = "📝 " + String(s.transcript);
          infoWrap.appendChild(txtEl);
        }

        left.appendChild(infoWrap);

        const right = document.createElement("div");
        right.style.display = "flex";
        right.style.flexWrap = "wrap";
        right.style.alignItems = "center";
        right.style.gap = "8px";

        const audio = document.createElement("audio");
        audio.controls = true;
        audio.preload = "none";
        audio.src = "/api/me/voice_clone/sample/" + encodeURIComponent(String(s.id)) + "/audio";
        audio.style.height = "30px";
        right.appendChild(audio);

        const applyLabel = s.is_active_reference ? "適用中" : (s.is_composite ? "この候補に切替" : "この単体で適用");
        const applyBtn = makeBtn(applyLabel, "btn btn-secondary btn-sm", async () => {
          const r = await fetch("/api/me/voice_clone/approve", {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ sample_id: s.id, use_now: true, guild_id: currentGuildId || null }),
          });
          const resData = await r.json().catch(() => ({}));
          if (r.ok) {
            if (resData.voice) {
              currentVoiceSettings = resData.voice;
              currentSelectedSpeakerId = resData.voice.speaker_id;
            }
            showToast("候補 #" + String(s.id) + " を適用しました（古いキャッシュも自動更新済み）", "success");
            if (typeof loadVoices === "function") loadVoices();
          } else {
            showToast(resData.error || "適用に失敗しました", "error");
          }
          loadMyVoiceClone();
        });
        if (s.is_active_reference) applyBtn.disabled = true;
        if (!s.is_laugh) right.appendChild(applyBtn);

        const delBtn = makeBtn("削除", "btn btn-danger btn-sm", async () => {
          const r = await fetch("/api/me/voice_clone/sample/" + encodeURIComponent(String(s.id)), {
            method: "DELETE",
            credentials: "same-origin",
          });
          const resData = await r.json().catch(() => ({}));
          if (r.ok) {
            showToast("サンプル #" + String(s.id) + " を削除しました", "success");
            loadMyVoiceClone();
          } else {
            showToast(resData.error || "削除に失敗しました", "error");
          }
        });
        if (s.is_active_reference) delBtn.disabled = true;
        right.appendChild(delBtn);

        row.appendChild(left);
        row.appendChild(right);
        return row;
      };

      if (compositeSamples.length > 0) {
        const compTitle = document.createElement("div");
        compTitle.style.fontSize = "12px";
        compTitle.style.fontWeight = "600";
        compTitle.style.marginTop = "4px";
        compTitle.textContent = "🧩 結合リファレンス候補 (" + String(compositeSamples.length) + "件)";
        list.appendChild(compTitle);
        compositeSamples.forEach((s) => list.appendChild(renderSampleRow(s, false)));
      }

      if (singleSamples.length > 0) {
        const singleTitle = document.createElement("div");
        singleTitle.style.fontSize = "12px";
        singleTitle.style.fontWeight = "600";
        singleTitle.style.marginTop = "8px";
        singleTitle.textContent = "🎙️ 単体サンプル (" + String(singleSamples.length) + "件)";
        list.appendChild(singleTitle);
        singleSamples.forEach((s) => list.appendChild(renderSampleRow(s, true)));
      }

      if (laughSamples.length > 0) {
        const laughTitle = document.createElement("div");
        laughTitle.style.fontSize = "12px";
        laughTitle.style.fontWeight = "600";
        laughTitle.style.marginTop = "8px";
        laughTitle.textContent = "😂 笑い声サンプル (" + String(laughSamples.length) + "件) — 「笑」「w」の笑い方の手本に使います";
        list.appendChild(laughTitle);
        laughSamples.forEach((s) => list.appendChild(renderSampleRow(s, false)));
      }
      loadMyVoiceCloneProgress();
      loadMyVoiceCloneShares();
    } catch (_e) {
      badge.textContent = "取得エラー";
    }
  }

  let vcPollTimer = null;
  let vcOverviewInFlight = false;
  let vcForcePollCount = 0;
  let disableKeyConfirmArmed = false;

  function stopAdminVoiceClonePolling() {
    if (vcPollTimer) {
      clearTimeout(vcPollTimer);
      vcPollTimer = null;
    }
    vcForcePollCount = 0;
  }

  function scheduleAdminVoiceClonePoll(delayMs) {
    if (vcPollTimer) {
      clearTimeout(vcPollTimer);
    }
    vcPollTimer = setTimeout(() => {
      vcPollTimer = null;
      loadAdminVoiceCloneOverview();
    }, delayMs || 6000);
  }

  function renderAdminVoiceCloneReports(reports) {
    const list = document.getElementById("admin-vc-reports-list");
    if (!list) return;
    list.replaceChildren();
    if (!reports || reports.length === 0) {
      const empty = document.createElement("div");
      empty.style.fontSize = "12px";
      empty.style.color = "var(--text-muted)";
      empty.textContent = "現在、未処理または履歴の通報はありません。";
      list.appendChild(empty);
      return;
    }
    reports.forEach((rep) => {
      const row = document.createElement("div");
      row.style.display = "flex";
      row.style.flexWrap = "wrap";
      row.style.justifyContent = "space-between";
      row.style.alignItems = "center";
      row.style.gap = "8px";
      row.style.padding = "8px 10px";
      row.style.borderRadius = "8px";
      row.style.border = "1px solid var(--border-color)";

      const info = document.createElement("div");
      info.style.fontSize = "12px";
      info.textContent =
        "#" + String(rep.id) + " [" + String(rep.status) + "] " +
        "対象: " + String(rep.target_user_id) +
        " / 通報者: " + String(rep.reporter_user_id) +
        " / 理由: " + String(rep.reason || "");

      const btns = document.createElement("div");
      btns.style.display = "flex";
      btns.style.gap = "6px";
      if (rep.status === "open") {
        btns.appendChild(makeBtn("却下", "btn btn-secondary btn-sm", async () => {
          const r = await fetch("/api/admin/voice_clone/reports/" + encodeURIComponent(String(rep.id)) + "/resolve", {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ status: "dismissed", purge_target: false }),
          });
          if (r.ok) showToast("通報を却下しました", "success");
          loadAdminVoiceCloneOverview();
        }));
        btns.appendChild(makeBtn("対象削除して解決", "btn btn-danger btn-sm", async () => {
          const r = await fetch("/api/admin/voice_clone/reports/" + encodeURIComponent(String(rep.id)) + "/resolve", {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ status: "resolved", purge_target: true }),
          });
          if (r.ok) showToast("対象データを強制削除し、通報を解決しました", "success");
          loadAdminVoiceCloneOverview();
        }));
      }
      row.appendChild(info);
      row.appendChild(btns);
      list.appendChild(row);
    });
  }

  async function loadAdminVoiceCloneOverview() {
    const keySummary = document.getElementById("vc-admin-key-summary");
    const keyActions = document.getElementById("vc-admin-key-actions");
    const statsGrid = document.getElementById("vc-admin-stats-grid");
    const workersList = document.getElementById("vc-admin-workers-list");
    const logBox = document.getElementById("vc-admin-deploy-log-box");
    const urlInput = document.getElementById("vc-admin-engine-url-input");
    const toInput = document.getElementById("vc-admin-timeout-input");
    const selInput = document.getElementById("vc-admin-selector-url-input");
    if (!keySummary || !workersList || vcOverviewInFlight) return;
    vcOverviewInFlight = true;

    try {
      const resp = await fetch("/api/admin/voice_clone/overview", { credentials: "same-origin" });
      if (!resp.ok) return;
      const data = await resp.json();

      // 1. 暗号鍵・サマリー
      const crypto = data.crypto || {};
      const srcLabel = crypto.key_source === "env" ? ".env (VOICE_CLONE_DATA_KEY)"
        : (crypto.key_source === "local_file" ? "ローカル自動生成鍵 (0600 / HA非同期)" : "未設定");
      keySummary.textContent = "暗号鍵: " + (crypto.enabled ? "有効 (" + srcLabel + ")" : "未設定（機能OFF）");
      if (keyActions) {
        keyActions.replaceChildren();
        if (!crypto.enabled) {
          keyActions.appendChild(makeBtn("🔐 ワンクリック初期セットアップ（鍵生成）", "btn btn-primary btn-sm", async () => {
            const r = await fetch("/api/admin/voice_clone/setup_key", {
              method: "POST",
              credentials: "same-origin",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ action: "generate" }),
            });
            if (r.ok) {
              showToast("ボイスクローン暗号鍵を自動生成しました", "success");
              if (typeof loadMyVoiceClone === "function") loadMyVoiceClone();
            } else {
              const e = await r.json().catch(() => ({}));
              showToast(e.error || "鍵生成に失敗しました", "error");
            }
            loadAdminVoiceCloneOverview();
          }));
        } else if (crypto.key_source === "local_file") {
          const lbl = disableKeyConfirmArmed ? "本当に無効化する（再クリック）" : "ローカル鍵を無効化";
          keyActions.appendChild(makeBtn(lbl, "btn btn-danger btn-sm", async () => {
            if (!disableKeyConfirmArmed) {
              disableKeyConfirmArmed = true;
              showToast("確認のためもう一度押してください（既存暗号データは復号不能になります）", "info");
              loadAdminVoiceCloneOverview();
              return;
            }
            disableKeyConfirmArmed = false;
            const r = await fetch("/api/admin/voice_clone/setup_key", {
              method: "POST",
              credentials: "same-origin",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ action: "disable" }),
            });
            if (r.ok) showToast("ローカル暗号鍵を削除し機能を無効化しました", "success");
            if (typeof loadMyVoiceClone === "function") loadMyVoiceClone();
            loadAdminVoiceCloneOverview();
          }));
        }
      }

      if (statsGrid) {
        statsGrid.replaceChildren();
        const st = data.stats || {};
        [
          ["登録ユーザー", st.total || 0],
          ["有効 (active)", st.active || 0],
          ["承認待ち", st.pending_approval || 0],
          ["収集中", st.collecting || 0],
          ["未処理通報", st.open_reports || 0],
        ].forEach(([label, val]) => {
          const box = document.createElement("div");
          box.style.padding = "10px";
          box.style.borderRadius = "8px";
          box.style.border = "1px solid var(--border-color)";
          box.style.textAlign = "center";
          const vEl = document.createElement("div");
          vEl.style.fontSize = "18px";
          vEl.style.fontWeight = "700";
          vEl.textContent = String(val);
          const lEl = document.createElement("div");
          lEl.style.fontSize = "11px";
          lEl.style.color = "var(--text-muted)";
          lEl.textContent = label;
          box.appendChild(vEl);
          box.appendChild(lEl);
          statsGrid.appendChild(box);
        });
      }

      // 2. Worker 一覧 & 自動デプロイ
      const workers = Array.isArray(data.workers) ? data.workers : [];
      workersList.replaceChildren();
      let hasActiveDeploy = false;
      const combinedLogs = [];

      if (workers.length === 0) {
        const empty = document.createElement("div");
        empty.style.fontSize = "12px";
        empty.style.color = "var(--text-muted)";
        empty.textContent = "登録済みの Worker ノードがありません。先に「Worker・負荷分散」から Worker を接続してください。";
        workersList.appendChild(empty);
      } else {
        const computeModeElTop = document.getElementById("vc-admin-compute-mode-select");
        const selectedComputeMode = computeModeElTop ? String(computeModeElTop.value || "gpu") : "gpu";
        const isMixedMode = selectedComputeMode === "mixed";
        workers.forEach((w) => {
          const vc = w.voice_clone || {};
          const dep = vc.deploy || {};
          if (["downloading", "building", "starting", "starting_slow"].includes(dep.state)) {
            hasActiveDeploy = true;
          }
          if (Array.isArray(dep.logs) && dep.logs.length > 0) {
            combinedLogs.push("[" + String(w.node_name) + "] " + dep.logs.slice(-12).join("\n"));
          } else if (Array.isArray(vc.container_logs) && vc.container_logs.length > 0) {
            combinedLogs.push("[" + String(w.node_name) + " container]\n" + vc.container_logs.slice(-10).join("\n"));
          }

          const row = document.createElement("div");
          row.style.display = "flex";
          row.style.flexWrap = "wrap";
          row.style.justifyContent = "space-between";
          row.style.alignItems = "center";
          row.style.gap = "10px";
          row.style.padding = "12px";
          row.style.borderRadius = "8px";
          row.style.border = "1px solid var(--border-color)";

          const left = document.createElement("div");
          const title = document.createElement("div");
          title.style.fontWeight = "600";
          title.style.fontSize = "13px";
          title.style.display = "flex";
          title.style.alignItems = "center";
          title.style.gap = "6px";
          title.style.flexWrap = "wrap";
          const nameSpan = document.createElement("span");
          nameSpan.textContent = String(w.node_name || w.ip);
          title.appendChild(nameSpan);
          title.appendChild(makeBadge(w.has_gpu ? "GPU" : "CPU", w.has_gpu ? "rgba(46,204,113,0.22)" : "rgba(149,165,166,0.22)", w.has_gpu ? "#2ecc71" : "#bdc3c7"));
          const vramGb = Number(w.vram_gb || 0);
          const gpuLower = String(w.gpu_name || "").toLowerCase();
          if (w.has_gpu && vramGb >= 16) {
            title.appendChild(makeBadge("⭐ 推奨", "rgba(241,196,15,0.22)", "#f1c40f"));
          } else if (w.has_gpu && ((vramGb > 0 && vramGb < 5.5) || gpuLower.includes("gtx 16"))) {
            title.appendChild(makeBadge("⚠️ VRAM/世代注意", "rgba(230,126,34,0.22)", "#e67e22"));
          }
          title.appendChild(makeBadge(vc.running ? "稼働中" : (vc.sleeping ? "待機中" : (dep.state || "停止")), vc.running ? "rgba(0,255,204,0.18)" : "rgba(88,101,242,0.18)", vc.running ? "#00ffcc" : "#99aab5"));

          const meta = document.createElement("div");
          meta.style.fontSize = "11px";
          meta.style.color = "var(--text-muted)";
          meta.style.marginTop = "4px";
          meta.textContent =
            "IP: " + String(w.ip) +
            " | GPU: " + String(w.gpu_name || (w.has_gpu ? "GPU搭載" : "なし")) +
            (w.vram_gb ? " (" + String(w.vram_gb) + "GB)" : "") +
            " | Agent: " + String(w.agent_version || "?") +
            (dep.message ? " | " + String(dep.message) : "");

          left.appendChild(title);
          left.appendChild(meta);

          const btns = document.createElement("div");
          btns.style.display = "flex";
          btns.style.gap = "6px";
          btns.style.flexWrap = "wrap";

          if (!w.online) {
            btns.appendChild(makeBadge("オフライン", "rgba(231,76,60,0.2)", "#e74c3c"));
          } else if (!w.has_gpu && !isMixedMode && !vc.running) {
            btns.appendChild(makeBadge("GPU必須（CPU混在モードで可）", "rgba(149,165,166,0.22)", "#95a5a6"));
          } else if (!w.supports_voice_clone_deploy) {
            btns.appendChild(makeBtn("⬆️ Agent更新", "btn btn-secondary btn-sm", async () => {
              const r = await fetch("/api/worker/update", {
                method: "POST",
                credentials: "same-origin",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ ip: w.ip, update_agent: true, update_engines: false, full: false }),
              });
              if (r.ok) {
                showToast(String(w.node_name) + " の Agent 更新を開始しました。数十秒後に「状態更新」を押してください", "success");
              } else {
                const e = await r.json().catch(() => ({}));
                showToast(e.error || "Agent更新要求に失敗しました", "error");
              }
            }));
          } else {
            const canDeployHere = Boolean(w.has_gpu || isMixedMode);
            // 混在モードでも GPU があれば GPU で動かす (最終判定は Master 側)
            const effComputeMode = w.has_gpu ? "gpu" : "cpu";
            let vramSelect = null;
            if (canDeployHere) {
              if (effComputeMode === "gpu") {
                const recFrac = Number(
                  w.recommended_vram_fraction ||
                    (vramGb >= 20 ? 0.33 : (vramGb >= 14 ? 0.50 : (vramGb >= 10 ? 0.72 : (vramGb > 0 ? 0.85 : 0.33))))
                );
                vramSelect = document.createElement("select");
                vramSelect.className = "form-control";
                vramSelect.style.width = "auto";
                vramSelect.style.fontSize = "11px";
                vramSelect.style.padding = "4px 6px";
                vramSelect.setAttribute("aria-label", "VRAM上限比率");
                const vramOptions = [
                  ["", "VRAM自動 (" + Math.round(recFrac * 100) + "%" + (vramGb > 0 ? " / 約" + (vramGb * recFrac).toFixed(1) + "GB" : "") + ")"],
                  ["0.33", "VRAM 33% (24GB向け)"],
                  ["0.5", "VRAM 50% (16GB向け)"],
                  ["0.72", "VRAM 72% (11-12GB向け)"],
                  ["0.85", "VRAM 85% (専用/8GB向け)"],
                ];
                vramOptions.forEach(([val, label]) => {
                  const opt = document.createElement("option");
                  opt.value = val;
                  opt.textContent = label;
                  vramSelect.appendChild(opt);
                });
                btns.appendChild(vramSelect);
              } else {
                btns.appendChild(makeBadge("CPU実行 (40字以内)", "rgba(52,152,219,0.20)", "#5dade2"));
              }
              const deployBtnLabel = (vc.running || vc.sleeping)
                ? "🔄 再デプロイ"
                : (effComputeMode === "cpu" ? "🚀 CPUデプロイ" : "🚀 デプロイ");
              btns.appendChild(makeBtn(deployBtnLabel, "btn btn-primary btn-sm", async () => {
                const deployModeEl = document.getElementById("vc-admin-deploy-mode-select");
                const payload = {
                  node_id: w.node_id,
                  ip: w.ip,
                  auto_setup_key: true,
                  deploy_mode: deployModeEl ? deployModeEl.value : "pull",
                  compute_mode: selectedComputeMode,
                };
                if (effComputeMode === "gpu" && vramSelect && vramSelect.value !== "") {
                  payload.vram_fraction = Number(vramSelect.value);
                }
                const r = await fetch("/api/admin/voice_clone/deploy", {
                  method: "POST",
                  credentials: "same-origin",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify(payload),
                });
                const res = await r.json().catch(() => ({}));
                if (r.ok) {
                  const modeNote = (res.compute_mode || effComputeMode) === "cpu"
                    ? " (CPU実行)"
                    : (res.vram_fraction ? " (VRAM上限 " + Math.round(Number(res.vram_fraction) * 100) + "%)" : "");
                  showToast(String(w.node_name) + " へのデプロイを開始しました" + modeNote + "。起動すると自動で登録されます", "success");
                  vcForcePollCount = 3;
                  if (typeof loadMyVoiceClone === "function") loadMyVoiceClone();
                } else {
                  showToast(res.error || "デプロイ開始に失敗しました", "error");
                }
                scheduleAdminVoiceClonePoll(1200);
                loadAdminVoiceCloneOverview();
              }));
            }
            if (vc.running || vc.sleeping) {
              btns.appendChild(makeBtn("🛑 停止", "btn btn-danger btn-sm", async () => {
                const r = await fetch("/api/admin/voice_clone/stop", {
                  method: "POST",
                  credentials: "same-origin",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({ node_id: w.node_id, ip: w.ip }),
                });
                if (r.ok) showToast(String(w.node_name) + " の推論エンジンを停止しました", "success");
                else showToast("停止に失敗しました", "error");
                loadAdminVoiceCloneOverview();
              }));
            }
          }

          row.appendChild(left);
          row.appendChild(btns);
          workersList.appendChild(row);
        });
      }

      if (logBox) {
        if (combinedLogs.length > 0) {
          logBox.style.display = "block";
          logBox.textContent = combinedLogs.join("\n---\n");
          logBox.scrollTop = logBox.scrollHeight;
        } else {
          logBox.style.display = "none";
        }
      }

      // 3. 接続設定フォーム反映 (ユーザーが編集中でなければ反映)
      const eng = data.engine || {};
      if (urlInput && document.activeElement !== urlInput) urlInput.value = eng.url || "";
      if (toInput && document.activeElement !== toInput) toInput.value = String(eng.timeout_seconds || 60);
      if (selInput && document.activeElement !== selInput) selInput.value = eng.selector_url || "";
      const unusedNote = document.getElementById("vc-admin-url-unused-note");
      if (unusedNote) unusedNote.hidden = !eng.url_unused;

      // 3.5 コレクタ稼働サマリー & 分散プール
      renderAdminCollectorSummary(data.collector || null);
      renderAdminPoolStatus(data.pool || []);

      // 4. 通報一覧
      renderAdminVoiceCloneReports(data.reports || []);

      if (hasActiveDeploy) {
        vcForcePollCount = 0;
        scheduleAdminVoiceClonePoll(6000);
      } else if (vcForcePollCount > 0) {
        vcForcePollCount -= 1;
        scheduleAdminVoiceClonePoll(3000);
      } else {
        stopAdminVoiceClonePolling();
      }
      return data.pool || [];
    } catch (_e) {
      // ignore non-admin
    } finally {
      vcOverviewInFlight = false;
    }
  }

  async function testAllVoiceCloneEngines() {
    const pool = await loadAdminVoiceCloneOverview();
    if (!pool) return;
    // 停止中のものと、使うときだけ起動するクラウドは対象に含めない
    const targets = pool.filter((p) => p.running && !p.starting && p.kind !== "modal");
    const ok = targets.filter((p) => p.health && p.health.available).length;
    if (targets.length === 0 && pool.some((p) => p.sleeping || p.starting)) {
      showToast("推論エンジンは待機中または起動中です。声を使う人が VC に入ると起動します", "success");
    } else if (targets.length === 0) showToast("稼働中の推論エンジンがありません", "error");
    else showToast("稼働中の " + targets.length + " 台のうち " + ok + " 台が応答しました", ok === targets.length ? "success" : "error");
  }

  async function saveAdminVoiceCloneConfig() {
    const urlInput = document.getElementById("vc-admin-engine-url-input");
    const toInput = document.getElementById("vc-admin-timeout-input");
    const selInput = document.getElementById("vc-admin-selector-url-input");
    const r = await fetch("/api/admin/voice_clone/config", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        engine_url: urlInput ? urlInput.value.trim() : "",
        timeout_seconds: toInput ? Number(toInput.value || 60) : 60,
        selector_url: selInput ? selInput.value.trim() : "",
      }),
    });
    const body = await r.json().catch(() => ({}));
    if (r.ok) {
      showToast("ボイスクローン接続設定を保存しました", "success");
      loadAdminVoiceCloneOverview();
    } else {
      showToast(body.error || "設定保存に失敗しました", "error");
    }
  }

  async function loadAdminVoiceCloneCloud(enabled = null) {
    const toggle = document.getElementById("vc-admin-cloud-toggle");
    if (!toggle || !(window.APP_USER_DATA && window.APP_USER_DATA.is_admin)) return;
    try {
      const r = await fetch("/api/admin/voice_clone/cloud", {
        credentials: "same-origin",
        ...(enabled === null ? {} : {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled }),
        }),
      });
      const body = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(body.error || "設定を変更できませんでした");
      toggle.checked = Boolean(body.enabled);
      toggle.disabled = false;
      if (enabled !== null) {
        showToast("クラウド推論を" + (body.enabled ? "ON" : "OFF") + "にしました", "success");
        loadMyVoiceCloneShares();
      }
    } catch (e) {
      if (enabled !== null) {
        toggle.checked = !enabled;
        showToast(e.message, "error");
      }
    }
  }

  async function loadAdminVoiceCloneReports() {
    return loadAdminVoiceCloneOverview();
  }

  function initVoiceCloneUI() {
    loadMyVoiceClone();
    const bindClick = (id, fn) => {
      const el = document.getElementById(id);
      if (el && !el.dataset.vcBound) {
        el.dataset.vcBound = "1";
        el.addEventListener("click", fn);
      }
    };
    bindClick("admin-vc-reports-refresh-btn", loadAdminVoiceCloneOverview);
    bindClick("vc-admin-overview-refresh-btn", loadAdminVoiceCloneOverview);
    bindClick("vc-admin-config-save-btn", saveAdminVoiceCloneConfig);
    bindClick("vc-admin-health-test-btn", testAllVoiceCloneEngines);
    const cloudToggle = document.getElementById("vc-admin-cloud-toggle");
    if (cloudToggle && !cloudToggle.dataset.vcBound) {
      cloudToggle.dataset.vcBound = "1";
      cloudToggle.addEventListener("change", () => loadAdminVoiceCloneCloud(cloudToggle.checked));
      loadAdminVoiceCloneCloud();
    }
    const computeSel = document.getElementById("vc-admin-compute-mode-select");
    if (computeSel && !computeSel.dataset.vcBound) {
      computeSel.dataset.vcBound = "1";
      computeSel.addEventListener("change", () => {
        loadAdminVoiceCloneOverview();
      });
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initVoiceCloneUI);
  } else {
    initVoiceCloneUI();
  }
  window.loadMyVoiceClone = loadMyVoiceClone;
  window.loadMyVoiceCloneShares = loadMyVoiceCloneShares;
  window.loadAdminVoiceCloneOverview = loadAdminVoiceCloneOverview;
  window.loadAdminVoiceCloneReports = loadAdminVoiceCloneReports;
  window.stopAdminVoiceClonePolling = stopAdminVoiceClonePolling;
  window.loadMyVoiceCloneProgress = loadMyVoiceCloneProgress;
  window.stopMyVoiceCloneProgressPolling = stopMyVoiceCloneProgressPolling;

  // --- Hayamimi Live (madpiero/hayamimi-cloud) 自動セットアップ UI (XSS ゼロ DOM API) ---
  let hmPollTimer = null;
  let hmInFlight = false;

  function stopHayamimiDeployPolling() {
    if (hmPollTimer) {
      clearInterval(hmPollTimer);
      hmPollTimer = null;
    }
  }

  function startHayamimiDeployPolling() {
    if (hmPollTimer) return;
    hmPollTimer = setInterval(() => {
      const box = document.getElementById("hayamimi-deploy-targets");
      if (!box || box.offsetParent === null) {
        stopHayamimiDeployPolling();
        return;
      }
      loadHayamimiDeployOverview(true);
    }, 3000);
  }

  async function applyHayamimiWsUrl(url) {
    const input = document.getElementById("cred-hayamimi-ws-url");
    if (input) input.value = url;
    try {
      const r = await fetch("/api/admin/credentials", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ hayamimi_ws_url: url }),
      });
      if (r.ok) {
        showToast("早耳 Live の接続 URL を反映しました: " + url, "success");
        if (typeof loadCredentials === "function") loadCredentials();
      } else {
        showToast("接続 URL の反映に失敗しました", "error");
      }
    } catch (_e) {
      showToast("接続 URL 反映中に通信エラーが発生しました", "error");
    }
  }

  async function deployHayamimiTarget(nodeId, ip) {
    const imgInput = document.getElementById("hayamimi-deploy-image");
    const autoChk = document.getElementById("hayamimi-deploy-auto-url");
    const imageRef = (imgInput && imgInput.value.trim()) || "madpiero/hayamimi-cloud:latest";
    const autoUrl = autoChk ? Boolean(autoChk.checked) : true;
    try {
      const r = await fetch("/api/admin/hayamimi/deploy", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ node_id: nodeId, ip: ip || "", image_ref: imageRef, auto_configure_url: autoUrl }),
      });
      const res = await r.json().catch(() => ({}));
      if (!r.ok) {
        showToast(res.error || res.message || "デプロイ開始に失敗しました", "error");
        return;
      }
      if (res.url_configured && res.target_ws_url) {
        const input = document.getElementById("cred-hayamimi-ws-url");
        if (input) input.value = res.target_ws_url;
        showToast("デプロイを開始し、接続 URL を自動設定しました", "success");
      } else if (res.url_switch_pending && res.target_ws_url) {
        showToast("デプロイを開始しました。既存の外部 URL は保護中のため、完了後に「この URL を適用」で切替できます。", "info");
      } else {
        showToast("Hayamimi Live のデプロイを開始しました", "success");
      }
      startHayamimiDeployPolling();
      loadHayamimiDeployOverview(true);
    } catch (_e) {
      showToast("デプロイ要求中に通信エラーが発生しました", "error");
    }
  }

  async function stopHayamimiTarget(nodeId, ip) {
    try {
      const r = await fetch("/api/admin/hayamimi/stop", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ node_id: nodeId, ip: ip || "" }),
      });
      const res = await r.json().catch(() => ({}));
      if (r.ok && res.success !== false) {
        showToast("Hayamimi Live コンテナを停止しました（モデルキャッシュは保持）", "success");
      } else {
        showToast(res.error || res.message || "停止に失敗しました", "error");
      }
      loadHayamimiDeployOverview(true);
    } catch (_e) {
      showToast("停止要求中に通信エラーが発生しました", "error");
    }
  }

  async function loadHayamimiDeployOverview(quiet) {
    const box = document.getElementById("hayamimi-deploy-targets");
    const logEl = document.getElementById("hayamimi-deploy-logs");
    if (!box || hmInFlight) return;
    hmInFlight = true;
    try {
      const r = await fetch("/api/admin/hayamimi/overview", { credentials: "same-origin" });
      if (!r.ok) return;
      const data = await r.json();
      const targets = Array.isArray(data.targets) ? data.targets : [];
      box.textContent = "";
      let activeDeploy = false;
      const combinedLogs = [];

      targets.forEach((t) => {
        const dep = t.deploy || {};
        const depState = String(dep.state || "idle");
        const isBusy = depState === "pulling" || depState === "starting";
        if (isBusy) activeDeploy = true;
        if (Array.isArray(dep.logs) && dep.logs.length > 0 && (isBusy || depState === "error" || depState === "starting_slow")) {
          combinedLogs.push("[" + (t.is_master ? "Master 本機" : String(t.node_id)) + "]");
          dep.logs.slice(-12).forEach((ln) => combinedLogs.push(String(ln)));
        }

        const row = document.createElement("div");
        row.style.display = "flex";
        row.style.flexWrap = "wrap";
        row.style.alignItems = "center";
        row.style.justifyContent = "space-between";
        row.style.gap = "8px";
        row.style.padding = "10px 12px";
        row.style.borderRadius = "8px";
        row.style.border = t.running ? "1px solid rgba(74,222,128,0.45)" : "1px solid var(--border-color)";
        row.style.background = "rgba(255,255,255,0.02)";

        const info = document.createElement("div");
        info.style.display = "flex";
        info.style.flexDirection = "column";
        info.style.gap = "3px";

        const title = document.createElement("div");
        title.style.fontSize = "12px";
        title.style.fontWeight = "600";
        title.textContent = t.is_master
          ? "🖥️ Master 本機（CPU・推奨）"
          : ("🧩 Worker (" + String(t.node_id || "-") + ")");

        const badge = document.createElement("span");
        badge.className = "badge";
        badge.style.marginLeft = "6px";
        if (isBusy) {
          badge.textContent = depState === "pulling" ? "取得中..." : "起動・モデル準備中...";
        } else if (depState === "error") {
          badge.textContent = "エラー";
        } else if (t.running && t.health && t.health.ready) {
          badge.textContent = "稼働中";
          badge.style.color = "#4ade80";
        } else if (t.running) {
          badge.textContent = "起動準備中";
        } else if (t.needs_agent_update) {
          badge.textContent = "Agent 要更新 (v" + String(t.min_agent_version || "3.15.21") + "+)";
        } else {
          badge.textContent = "未起動";
        }
        title.appendChild(badge);
        info.appendChild(title);

        const sub = document.createElement("div");
        sub.style.fontSize = "11px";
        sub.style.color = "var(--text-muted)";
        let subText = t.is_master
          ? ("Docker Socket: " + (t.docker_available ? "利用可能" : "未マウント"))
          : ("IP: " + String(t.ip || "-") + " | Agent: " + String(t.agent_version || "?"));
        if (t.suggested_ws_url) subText += " | " + String(t.suggested_ws_url);
        if (depState === "error" && dep.error) subText += " | エラー: " + String(dep.error);
        sub.textContent = subText;
        info.appendChild(sub);

        const actions = document.createElement("div");
        actions.style.display = "flex";
        actions.style.flexWrap = "wrap";
        actions.style.gap = "6px";

        const deployBtn = document.createElement("button");
        deployBtn.type = "button";
        deployBtn.className = "btn btn-primary btn-sm";
        deployBtn.textContent = t.running ? "🔄 再デプロイ" : "🚀 デプロイ";
        deployBtn.disabled = Boolean(isBusy || t.needs_agent_update || (t.is_master && !t.docker_available));
        deployBtn.addEventListener("click", () => deployHayamimiTarget(String(t.node_id), String(t.ip || "")));
        actions.appendChild(deployBtn);

        if (t.running) {
          if (t.suggested_ws_url && String(data.hayamimi_ws_url || "") !== String(t.suggested_ws_url)) {
            const useBtn = document.createElement("button");
            useBtn.type = "button";
            useBtn.className = "btn btn-secondary btn-sm";
            useBtn.textContent = "🔗 この URL を適用";
            useBtn.addEventListener("click", () => applyHayamimiWsUrl(String(t.suggested_ws_url)));
            actions.appendChild(useBtn);
          }
          const stopBtn = document.createElement("button");
          stopBtn.type = "button";
          stopBtn.className = "btn btn-danger btn-sm";
          stopBtn.textContent = "⏹️ 停止";
          stopBtn.disabled = Boolean(isBusy);
          stopBtn.addEventListener("click", () => stopHayamimiTarget(String(t.node_id), String(t.ip || "")));
          actions.appendChild(stopBtn);
        }

        row.appendChild(info);
        row.appendChild(actions);
        box.appendChild(row);
      });

      if (logEl) {
        if (combinedLogs.length > 0) {
          logEl.style.display = "block";
          logEl.textContent = combinedLogs.join("\n");
        } else if (!quiet) {
          logEl.style.display = "none";
          logEl.textContent = "";
        }
      }

      if (activeDeploy) startHayamimiDeployPolling();
      else stopHayamimiDeployPolling();
    } catch (_e) {
      // noop
    } finally {
      hmInFlight = false;
    }
  }

  function initHayamimiDeployUI() {
    const refreshBtn = document.getElementById("hayamimi-deploy-refresh-btn");
    if (refreshBtn && !refreshBtn.dataset.hmBound) {
      refreshBtn.dataset.hmBound = "1";
      refreshBtn.addEventListener("click", () => loadHayamimiDeployOverview(false));
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initHayamimiDeployUI);
  } else {
    initHayamimiDeployUI();
  }
  window.loadHayamimiDeployOverview = loadHayamimiDeployOverview;
  window.stopHayamimiDeployPolling = stopHayamimiDeployPolling;
})();
