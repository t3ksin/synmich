// Synmich v3.0.0 Web UI client (vanilla ES module, zero build step)

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const SHARED_DESCRIPTIONS = {
  link: "Keep Synology's exact sharing, owners and permissions (recommended).",
  duplicate: "Give each user their own separate copy with only their own photos.",
  ignore: "Skip shared albums entirely (only personal albums are migrated).",
};

const state = {
  config: null,
  activeTab: "synology",
  editingUserIndex: null,
  editingUserOrigName: null,
  synoSelectedAlbums: new Set(),
  synoAlbumsCache: null,
  backupSelectedAlbums: new Set(),
  backupAlbumsCache: null,
  backupPresets: [],
  takeoutPaths: [],
  folderPaths: [],
  takeoutEditedMode: "both",
  backupOwnerOnly: false,
  reportKind: "failures",
  reportErrorCode: "",
  activeOtpId: null,
  browseCallback: null,
  browsePath: "",
  sse: null,
  wasJobActive: false,
};

// ------------------------------------------------------------------ helpers
async function api(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  if (res.status === 401) {
    $("#auth-gate").classList.remove("hidden");
    throw new Error("Authentication required");
  }
  const text = await res.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    data = { detail: text };
  }
  if (!res.ok) {
    throw new Error(data.detail || data.error || `HTTP ${res.status}`);
  }
  return data;
}

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = String(v);
    else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
    else if (v !== null && v !== undefined) node.setAttribute(k, String(v));
  }
  for (const child of children) {
    if (typeof child === "string") node.appendChild(document.createTextNode(child));
    else if (child) node.appendChild(child);
  }
  return node;
}

function fmtDuration(sec) {
  sec = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m`;
  return `${m}m ${String(s).padStart(2, "0")}s`;
}

function fmtBytes(b) {
  if (!b) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  let n = b;
  while (n >= 1024 && i < units.length - 1) {
    n /= 1024;
    i += 1;
  }
  return `${n.toFixed(i >= 2 ? 1 : 0)} ${units[i]}`;
}

function setStatus(selector, msg, tone = "muted") {
  const node = $(selector);
  if (!node) return;
  node.textContent = msg;
  node.className = `status-line ${tone === "ok" ? "c-green" : tone === "err" ? "c-red" : "muted"}`;
}

// ------------------------------------------------------------------ config
async function loadConfig() {
  const data = await api("/api/config");
  state.config = data.config;
  const cfg = state.config;

  $("#cfg-syno-url").value = cfg.synology?.url || "";
  $("#cfg-immich-url").value = cfg.immich?.url || "";
  $("#cfg-verify-ssl").checked = Boolean(cfg.synology?.verify_ssl);

  const mig = cfg.migration || {};
  setSegmented("syno-albums-mode", mig.albums_mode || "all");
  setSegmented("syno-shared-mode", mig.shared_albums_mode || "link");
  $("#shared-mode-desc").textContent = SHARED_DESCRIPTIONS[mig.shared_albums_mode || "link"] || "";
  $("#opt-timeline").checked = mig.include_timeline !== false;
  $("#opt-shared-space").checked = mig.include_shared_space !== false;
  $("#opt-external").checked = Boolean(mig.external_library_mode);
  $("#opt-sync-metadata").checked = mig.sync_metadata !== false;
  $("#syno-albums-card").classList.toggle("hidden", (mig.albums_mode || "all") !== "select");

  const workers = cfg.execution?.workers || 4;
  $("#opt-workers").value = workers;
  $("#opt-workers-val").textContent = String(workers);

  state.synoSelectedAlbums = new Set(mig.selected_albums || []);
  $("#syno-sel-count").textContent = `${state.synoSelectedAlbums.size} selected`;

  renderUsers();
  renderTakeoutUsers();
}

function pullConfigFromUI() {
  const cfg = state.config;
  cfg.synology = cfg.synology || {};
  cfg.immich = cfg.immich || {};
  cfg.migration = cfg.migration || {};
  cfg.execution = cfg.execution || {};

  cfg.synology.url = $("#cfg-syno-url").value.trim();
  cfg.synology.verify_ssl = $("#cfg-verify-ssl").checked;
  cfg.immich.url = $("#cfg-immich-url").value.trim();

  cfg.migration.albums_mode = getSegmented("syno-albums-mode");
  cfg.migration.shared_albums_mode = getSegmented("syno-shared-mode");
  cfg.migration.include_timeline = $("#opt-timeline").checked;
  cfg.migration.include_shared_space = $("#opt-shared-space").checked;
  cfg.migration.external_library_mode = $("#opt-external").checked;
  cfg.migration.sync_metadata = $("#opt-sync-metadata").checked;
  cfg.migration.selected_albums = Array.from(state.synoSelectedAlbums);
  cfg.execution.workers = Number($("#opt-workers").value) || 4;
  return cfg;
}

async function saveConfigToServer(silent = false) {
  pullConfigFromUI();
  try {
    const res = await api("/api/config", {
      method: "PUT",
      body: JSON.stringify(state.config),
    });
    state.config = res.config;
    renderUsers();
    renderTakeoutUsers();
    if (!silent) {
      setStatus("#settings-status", "Settings saved.", "ok");
    }
    return true;
  } catch (e) {
    setStatus("#settings-status", `Save failed: ${e.message}`, "err");
    if (!silent) return false;
    throw e;
  }
}

function renderUsers() {
  const list = $("#users-list");
  list.replaceChildren();
  const users = state.config?.users || [];
  $("#users-count").textContent = `${users.length}`;
  if (!users.length) {
    list.appendChild(el("div", { class: "hint", text: "No user configured yet." }));
    return;
  }
  users.forEach((u, idx) => {
    const label = u.name || u.syno_username || "user";
    const row = el("div", { class: "user-row" }, [
      el("span", { class: "user-name", text: label }),
      el("button", {
        type: "button",
        class: "btn btn-blue btn-sm",
        text: "Edit",
        onclick: () => openUserModal(idx),
      }),
      el("button", {
        type: "button",
        class: "btn btn-red btn-sm",
        text: "Remove",
        onclick: async () => {
          const removed = state.config.users.splice(idx, 1);
          try {
            await saveConfigToServer(true);
          } catch (e) {
            state.config.users.splice(idx, 0, ...removed);
            renderUsers();
            alert(`Could not remove user: ${e.message}`);
          }
        },
      }),
    ]);
    list.appendChild(row);
  });
}

function renderTakeoutUsers() {
  const users = state.config?.users || [];
  for (const selId of ["#takeout-user", "#folder-user"]) {
    const sel = $(selId);
    const prev = sel.value;
    sel.replaceChildren();
    if (!users.length) {
      sel.appendChild(el("option", { value: "", text: "Add a user in Settings first" }));
      continue;
    }
    users.forEach((u) => {
      const name = u.name || u.syno_username || "user";
      sel.appendChild(el("option", { value: name, text: name }));
    });
    if (prev && users.some((u) => (u.name || u.syno_username) === prev)) {
      sel.value = prev;
    }
  }
  renderShareCheckboxes("takeout");
  renderShareCheckboxes("folder");
}

function renderShareCheckboxes(prefix) {
  const host = $(`#${prefix}-share-users`);
  const owner = $(`#${prefix}-user`).value;
  host.replaceChildren();
  const others = (state.config?.users || [])
    .map((u) => u.name || u.syno_username || "")
    .filter((n) => n && n !== owner);
  if (!others.length) {
    host.appendChild(el("span", { class: "hint", text: "Add another Immich user in Settings to enable sharing." }));
    return;
  }
  for (const name of others) {
    const cb = el("input", { type: "checkbox", value: name });
    host.appendChild(el("label", { class: "check-row" }, [cb, el("span", { text: name })]));
  }
}

function getSelectedShareUsers(prefix) {
  return Array.from(document.querySelectorAll(`#${prefix}-share-users input:checked`)).map((i) => i.value);
}

$("#takeout-user").addEventListener("change", () => renderShareCheckboxes("takeout"));
$("#folder-user").addEventListener("change", () => renderShareCheckboxes("folder"));

function renderPathChips(kind) {
  const arr = kind === "takeout" ? state.takeoutPaths : state.folderPaths;
  const host = $(`#${kind}-paths-list`);
  host.replaceChildren();
  arr.forEach((p, idx) => {
    host.appendChild(
      el("span", { class: "chip" }, [
        p,
        " ",
        el("button", {
          type: "button",
          class: "btn btn-red btn-sm",
          style: "padding:1px 5px;margin-left:4px;",
          text: "×",
          onclick: () => {
            arr.splice(idx, 1);
            renderPathChips(kind);
          },
        }),
      ])
    );
  });
}

function collectSourcePaths(kind) {
  const arr = kind === "takeout" ? state.takeoutPaths : state.folderPaths;
  const typed = $(`#${kind}-path`).value.trim();
  const all = [...arr];
  if (typed && !all.includes(typed)) all.push(typed);
  return all;
}

// ------------------------------------------------------------------ user modal
function openUserModal(index = null) {
  state.editingUserIndex = index;
  const u = index !== null ? state.config.users[index] : null;
  state.editingUserOrigName = u ? (u.name || u.syno_username || "") : null;
  $("#dlg-user-title").textContent = u ? `Edit user: ${u.name}` : "Add user";
  $("#u-name").value = u?.name || "";
  $("#u-syno-user").value = u?.syno_username || "";
  $("#u-syno-pass").value = "";
  $("#u-immich-key").value = "";
  $("#u-pass-hint").textContent = u?.has_syno_password ? "(saved)" : "";
  $("#u-key-hint").textContent = u?.has_immich_api_key ? "(saved)" : "";
  setStatus("#u-test-status", "");
  $("#dlg-user").showModal();
}

$("#btn-test-user").addEventListener("click", async () => {
  setStatus("#u-test-status", "Testing connection (watch for 2FA prompt if enabled)…");
  try {
    const mode = $("#u-syno-user").value.trim() ? "migrate" : "manage";
    const res = await api("/api/users/test", {
      method: "POST",
      body: JSON.stringify({
        mode,
        syno_url: $("#cfg-syno-url").value.trim(),
        verify_ssl: $("#cfg-verify-ssl").checked,
        immich_url: $("#cfg-immich-url").value.trim(),
        name: $("#u-name").value.trim(),
        syno_username: $("#u-syno-user").value.trim(),
        syno_password: $("#u-syno-pass").value,
        immich_api_key: $("#u-immich-key").value.trim(),
      }),
    });
    if (res.ok) {
      const parts = [];
      if (res.syno_user_id != null) parts.push(`Synology OK (id=${res.syno_user_id})`);
      if (res.immich_email) parts.push(`Immich OK (${res.immich_email})`);
      setStatus("#u-test-status", parts.join(" · ") || "Connection OK", "ok");
    } else {
      setStatus("#u-test-status", res.error || "Connection failed", "err");
    }
  } catch (e) {
    setStatus("#u-test-status", e.message, "err");
  }
});

$("#user-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const entry = {
    name: $("#u-name").value.trim(),
    syno_username: $("#u-syno-user").value.trim(),
    syno_password: $("#u-syno-pass").value,
    immich_api_key: $("#u-immich-key").value.trim(),
  };
  if (state.editingUserIndex !== null && state.editingUserOrigName) {
    entry._orig_name = state.editingUserOrigName;
  }
  const prevUsers = [...(state.config.users || [])];
  if (state.editingUserIndex !== null) {
    state.config.users[state.editingUserIndex] = entry;
  } else {
    state.config.users.push(entry);
  }
  try {
    await saveConfigToServer(true);
    $("#dlg-user").close();
  } catch (err) {
    state.config.users = prevUsers;
    setStatus("#u-test-status", `Save failed: ${err.message}`, "err");
  }
});

// ------------------------------------------------------------------ segmented
function setSegmented(group, value) {
  $$(`.segmented[data-group="${group}"] .seg`).forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.value === value);
  });
}

function getSegmented(group) {
  return $(`.segmented[data-group="${group}"] .seg.active`)?.dataset.value || "";
}

$$(".segmented .seg").forEach((btn) => {
  btn.addEventListener("click", () => {
    const group = btn.closest(".segmented").dataset.group;
    setSegmented(group, btn.dataset.value);
    if (group === "syno-albums-mode") {
      $("#syno-albums-card").classList.toggle("hidden", btn.dataset.value !== "select");
    } else if (group === "syno-shared-mode") {
      $("#shared-mode-desc").textContent = SHARED_DESCRIPTIONS[btn.dataset.value] || "";
    } else if (group === "takeout-edited-mode") {
      state.takeoutEditedMode = btn.dataset.value;
    } else if (group === "backup-albums-mode") {
      $("#backup-albums-card").classList.toggle("hidden", btn.dataset.value !== "select");
    } else if (group === "backup-owner-mode") {
      state.backupOwnerOnly = btn.dataset.value === "owner";
    } else if (group === "report-view") {
      state.reportKind = btn.dataset.value;
      state.reportErrorCode = "";
      refreshReport();
    }
  });
});

// ------------------------------------------------------------------ tabs
$$(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    $$(".tab").forEach((t) => {
      t.classList.toggle("active", t === tab);
      t.setAttribute("aria-selected", t === tab ? "true" : "false");
    });
    const id = tab.dataset.tab;
    state.activeTab = id;
    $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `panel-${id}`));
    if (id === "failures") refreshReport();
  });
});

// ------------------------------------------------------------------ Synology albums
function renderSynoAlbums() {
  const box = $("#syno-albums-box");
  box.replaceChildren();
  const data = state.synoAlbumsCache;
  if (!data) return;
  const q = $("#syno-album-search").value.trim().toLowerCase();
  for (const [owner, albums] of Object.entries(data.groups || {})) {
    const filtered = albums.filter((a) => !q || a.name.toLowerCase().includes(q));
    if (!filtered.length) continue;
    box.appendChild(el("div", { class: "album-group-title", text: `${owner} (${filtered.length})` }));
    for (const a of filtered) {
      const cb = el("input", { type: "checkbox" });
      cb.checked = state.synoSelectedAlbums.has(a.key);
      cb.addEventListener("change", () => {
        if (cb.checked) state.synoSelectedAlbums.add(a.key);
        else state.synoSelectedAlbums.delete(a.key);
        $("#syno-sel-count").textContent = `${state.synoSelectedAlbums.size} selected`;
      });
      const sharedTxt = a.shared ? ` · shared` : "";
      box.appendChild(
        el("label", { class: "album-row" }, [
          el("span", { class: "check-row" }, [cb, el("span", { text: a.name })]),
          el("span", { class: "muted", text: `${a.item_count} items${sharedTxt}` }),
        ])
      );
    }
  }
  $("#syno-sel-count").textContent = `${state.synoSelectedAlbums.size} selected`;
}

$("#btn-load-syno-albums").addEventListener("click", async () => {
  const box = $("#syno-albums-box");
  box.replaceChildren(el("p", { class: "muted", text: "Loading Synology albums…" }));
  try {
    await saveConfigToServer(true);
    state.synoAlbumsCache = await api("/api/synology/albums");
    renderSynoAlbums();
  } catch (e) {
    box.replaceChildren(el("p", { class: "c-red", text: e.message }));
  }
});

$("#syno-album-search").addEventListener("input", renderSynoAlbums);
$("#btn-syno-check-all").addEventListener("click", () => {
  if (!state.synoAlbumsCache) return;
  Object.values(state.synoAlbumsCache.groups || {}).flat().forEach((a) => state.synoSelectedAlbums.add(a.key));
  renderSynoAlbums();
});
$("#btn-syno-uncheck-all").addEventListener("click", () => {
  state.synoSelectedAlbums.clear();
  renderSynoAlbums();
});

// ------------------------------------------------------------------ Takeout
$("#btn-takeout-scan").addEventListener("click", async () => {
  const paths = collectSourcePaths("takeout");
  if (!paths.length) {
    $("#takeout-scan-status").textContent = "Add at least one Takeout folder or ZIP path first.";
    return;
  }
  $("#takeout-scan-status").textContent = `Scanning ${paths.length} path(s)…`;
  try {
    const res = await api("/api/takeout/scan", {
      method: "POST",
      body: JSON.stringify({
        paths,
        edited_mode: state.takeoutEditedMode,
        include_trash: $("#takeout-include-trash").checked,
      }),
    });
    $("#takeout-scan-status").textContent = `Scanned ${res.archives_scanned} archive(s) (${fmtBytes(res.total_bytes)}).`;
    const grid = $("#takeout-preview-grid");
    grid.replaceChildren();
    const kpis = [
      [res.total_media, "Media items"],
      [res.albums_count, "Albums"],
      [res.live_photos_paired, "Live Photos"],
      [res.dates_restored, "Dates from JSON"],
      [res.gps_restored, "GPS restored"],
      [res.favorites_count, "Favorites"],
      [res.json_missing, "No JSON"],
      [res.trashed_skipped, "Trash skipped"],
    ];
    for (const [val, lbl] of kpis) {
      grid.appendChild(el("div", { class: "kpi-card" }, [
        el("strong", { text: String(val) }),
        el("span", { text: lbl }),
      ]));
    }
    const chips = $("#takeout-albums-preview");
    chips.replaceChildren();
    for (const a of (res.albums || []).slice(0, 40)) {
      chips.appendChild(el("span", { class: "chip", text: `${a.name} (${a.count})` }));
    }
    $("#takeout-preview-card").classList.remove("hidden");
  } catch (e) {
    $("#takeout-scan-status").textContent = e.message;
  }
});

// ------------------------------------------------------------------ Local Folder
$("#btn-folder-scan").addEventListener("click", async () => {
  const paths = collectSourcePaths("folder");
  if (!paths.length) {
    $("#folder-scan-status").textContent = "Add at least one local folder first.";
    return;
  }
  $("#folder-scan-status").textContent = "Scanning folder(s)…";
  try {
    const res = await api("/api/folder/scan", {
      method: "POST",
      body: JSON.stringify({
        paths,
        albums_from_subfolders: $("#folder-subfolders-albums").checked,
      }),
    });
    $("#folder-scan-status").textContent = `Ready (${fmtBytes(res.total_bytes)}).`;
    const grid = $("#folder-preview-grid");
    grid.replaceChildren();
    for (const [val, lbl] of [
      [res.total_media, "Media items"],
      [res.total_videos, "Videos"],
      [res.live_photos_paired, "Live Photos"],
      [res.albums_count, "Subfolder albums"],
    ]) {
      grid.appendChild(el("div", { class: "kpi-card" }, [
        el("strong", { text: String(val) }),
        el("span", { text: lbl }),
      ]));
    }
    const chips = $("#folder-albums-preview");
    chips.replaceChildren();
    for (const a of (res.albums || []).slice(0, 40)) {
      chips.appendChild(el("span", { class: "chip", text: `${a.name} (${a.count})` }));
    }
    $("#folder-preview-card").classList.remove("hidden");
  } catch (e) {
    $("#folder-scan-status").textContent = e.message;
  }
});

// ------------------------------------------------------------------ Audit
$("#btn-run-audit").addEventListener("click", async () => {
  const box = $("#audit-box");
  box.replaceChildren(el("p", { class: "muted", text: "Comparing Synology and Immich albums…" }));
  try {
    await saveConfigToServer(true);
    const report = await api("/api/audit");
    const t = report.totals || {};
    const sum = $("#audit-summary");
    sum.replaceChildren();
    for (const [val, lbl] of [
      [t.matched_albums, "Matched albums"],
      [t.mismatch_albums, "Incomplete"],
      [t.missing_albums, "Missing in Immich"],
      [t.empty_immich_albums, "Empty in Immich"],
      [t.unresolved_failures, "Unresolved fails"],
    ]) {
      sum.appendChild(el("div", { class: "kpi-card" }, [
        el("strong", { text: String(val || 0) }),
        el("span", { text: lbl }),
      ]));
    }
    sum.classList.remove("hidden");
    const needsRepair = (t.mismatch_albums || 0) + (t.missing_albums || 0) + (t.unresolved_failures || 0) > 0;
    $("#btn-audit-repair").classList.toggle("hidden", !needsRepair);

    box.replaceChildren();
    for (const u of report.users || []) {
      box.appendChild(el("div", {
        class: "album-group-title",
        text: `${u.user} — Syno: ${u.syno_albums} albums · Immich: ${u.immich_albums} albums · Missing: ${u.missing_albums} · Incomplete: ${u.mismatch_albums}`,
      }));
      if (u.error) {
        box.appendChild(el("p", { class: "c-red", text: u.error }));
      }
      for (const a of u.albums || []) {
        const cls = a.status === "ok" ? "c-green" : a.status === "missing" ? "c-red" : "c-amber";
        box.appendChild(el("div", { class: "album-row" }, [
          el("span", { text: a.name }),
          el("span", { class: cls, text: `${a.status.toUpperCase()} (Syno ${a.syno_count} / Immich ${a.immich_count})` }),
        ]));
      }
    }
  } catch (e) {
    box.replaceChildren(el("p", { class: "c-red", text: e.message }));
  }
});

$("#btn-audit-repair").addEventListener("click", () => startSynologyJob({ syncMode: true }));

// ------------------------------------------------------------------ Immich Albums
let immichAlbumsCache = null;
function renderImmichAlbums() {
  const box = $("#immich-albums-box");
  box.replaceChildren();
  if (!immichAlbumsCache) return;
  const q = $("#immich-album-search").value.trim().toLowerCase();
  for (const [uname, info] of Object.entries(immichAlbumsCache.groups || {})) {
    box.appendChild(el("div", {
      class: "album-group-title",
      text: `${uname}${info.email ? ` (${info.email})` : ""} — ${info.albums.length} album(s)`,
    }));
    const filtered = info.albums.filter((a) => !q || a.name.toLowerCase().includes(q));
    for (const a of filtered) {
      const row = el("div", { class: "album-row" }, [
        el("span", { text: `${a.name} (${a.asset_count} assets)` }),
        el("button", {
          type: "button",
          class: "btn btn-amber btn-sm",
          text: "Rename",
          onclick: async () => {
            const next = window.prompt("New album name:", a.name);
            if (!next || next.trim() === a.name) return;
            try {
              await api(`/api/immich/albums/${encodeURIComponent(a.id)}`, {
                method: "PATCH",
                body: JSON.stringify({ user_name: uname, new_name: next.trim() }),
              });
              a.name = next.trim();
              renderImmichAlbums();
            } catch (e) {
              alert(`Rename failed: ${e.message}`);
            }
          },
        }),
      ]);
      box.appendChild(row);
    }
  }
}

$("#btn-load-immich-albums").addEventListener("click", async () => {
  const box = $("#immich-albums-box");
  box.replaceChildren(el("p", { class: "muted", text: "Loading Immich albums…" }));
  try {
    await saveConfigToServer(true);
    immichAlbumsCache = await api("/api/immich/albums");
    renderImmichAlbums();
  } catch (e) {
    box.replaceChildren(el("p", { class: "c-red", text: e.message }));
  }
});
$("#immich-album-search").addEventListener("input", renderImmichAlbums);

// ------------------------------------------------------------------ Failures & Duplicates
async function refreshSummaryBadges() {
  try {
    const data = await api("/api/state/summary");
    const unresolved = data.summary?.unresolved_failed || 0;
    const badge = $("#nav-fail-badge");
    badge.textContent = String(unresolved);
    badge.classList.toggle("hidden", unresolved === 0);

    const synoFails = await api("/api/state/failures?source=synology&limit=1");
    $("#retry-syno-count").textContent = String(synoFails.total || 0);
    $("#btn-retry-syno").classList.toggle("hidden", !synoFails.total);

    const takeoutFails = await api("/api/state/failures?source=takeout&limit=1");
    $("#retry-takeout-count").textContent = String(takeoutFails.total || 0);
    $("#btn-retry-takeout").classList.toggle("hidden", !takeoutFails.total);

    const folderFails = await api("/api/state/failures?source=folder&limit=1");
    $("#retry-folder-count").textContent = String(folderFails.total || 0);
    $("#btn-retry-folder").classList.toggle("hidden", !folderFails.total);
  } catch {
    // ignore before login
  }
}

async function refreshReport() {
  const source = $("#report-source").value;
  const search = $("#report-search").value.trim();
  const qs = new URLSearchParams();
  if (source) qs.set("source", source);
  if (search) qs.set("search", search);
  if (state.reportKind === "failures" && state.reportErrorCode) {
    qs.set("error_code", state.reportErrorCode);
  }
  $("#btn-export-csv").href = `/api/state/export.csv?kind=${state.reportKind}${source ? `&source=${encodeURIComponent(source)}` : ""}`;

  const endpoint = state.reportKind === "failures" ? "/api/state/failures" : "/api/state/duplicates";
  let data;
  try {
    data = await api(`${endpoint}?${qs.toString()}`);
  } catch (e) {
    $("#report-footer").textContent = `Could not load report: ${e.message}`;
    return;
  }

  const breakdownEl = $("#failure-breakdown");
  breakdownEl.replaceChildren();
  if (state.reportKind === "failures" && data.breakdown) {
    for (const [code, cnt] of Object.entries(data.breakdown)) {
      const chip = el("button", {
        type: "button",
        class: `chip ${state.reportErrorCode === code ? "active" : ""}`,
        text: `${code}: ${cnt}`,
        onclick: () => {
          state.reportErrorCode = state.reportErrorCode === code ? "" : code;
          refreshReport();
        },
      });
      breakdownEl.appendChild(chip);
    }
  }

  const thead = $("#report-thead");
  const tbody = $("#report-tbody");
  thead.replaceChildren();
  tbody.replaceChildren();

  if (state.reportKind === "failures") {
    thead.appendChild(el("tr", {}, ["Source", "User", "Filename", "Error", "Detail", "Tries"].map((h) => el("th", { text: h }))));
    for (const r of data.items || []) {
      tbody.appendChild(el("tr", {}, [
        el("td", { text: r.source }),
        el("td", { text: r.user }),
        el("td", { text: r.filename || r.item_id }),
        el("td", { class: "c-red", text: r.error_code }),
        el("td", { text: (r.error_detail || "").slice(0, 90) }),
        el("td", { text: String(r.attempts) }),
      ]));
    }
  } else {
    thead.appendChild(el("tr", {}, ["Source", "User", "Filename", "Immich ID", "Recorded"].map((h) => el("th", { text: h }))));
    for (const r of data.items || []) {
      tbody.appendChild(el("tr", {}, [
        el("td", { text: r.source }),
        el("td", { text: r.user }),
        el("td", { text: r.filename || r.item_id }),
        el("td", { class: "c-blue", text: r.immich_id }),
        el("td", { text: r.updated_at }),
      ]));
    }
  }
  $("#report-footer").textContent = `Showing ${(data.items || []).length} of ${data.total || 0} record(s).`;
}

$("#btn-refresh-report").addEventListener("click", refreshReport);
$("#report-source").addEventListener("change", refreshReport);
$("#report-search").addEventListener("input", refreshReport);

// ------------------------------------------------------------------ Jobs & SSE
async function startSynologyJob({ retryFailedOnly = false, syncMode = false } = {}) {
  try {
    await saveConfigToServer(true);
    await api("/api/jobs/synology-migrate", {
      method: "POST",
      body: JSON.stringify({ retry_failed_only: retryFailedOnly, sync_mode: syncMode }),
    });
  } catch (e) {
    alert(e.message);
  }
}

$("#btn-start-syno").addEventListener("click", () => startSynologyJob());
$("#btn-sync-syno").addEventListener("click", () => startSynologyJob({ syncMode: true }));
$("#btn-retry-syno").addEventListener("click", () => startSynologyJob({ retryFailedOnly: true }));

async function startTakeoutJob(retryFailedOnly) {
  const paths = collectSourcePaths("takeout");
  const userName = $("#takeout-user").value;
  if (!paths.length || !userName) {
    alert("Add at least one Takeout folder/ZIP and choose a target Immich user first.");
    return;
  }
  try {
    await saveConfigToServer(true);
    await api("/api/jobs/takeout-migrate", {
      method: "POST",
      body: JSON.stringify({
        paths,
        user_name: userName,
        workers: Number($("#takeout-workers").value) || 4,
        edited_mode: state.takeoutEditedMode,
        include_trash: $("#takeout-include-trash").checked,
        retry_failed_only: retryFailedOnly,
        share_with: getSelectedShareUsers("takeout"),
      }),
    });
  } catch (e) {
    alert(e.message);
  }
}

$("#btn-start-takeout").addEventListener("click", () => startTakeoutJob(false));
$("#btn-retry-takeout").addEventListener("click", () => startTakeoutJob(true));

async function startFolderJob(retryFailedOnly) {
  const paths = collectSourcePaths("folder");
  const userName = $("#folder-user").value;
  if (!paths.length || !userName) {
    alert("Add at least one local folder and choose a target Immich user first.");
    return;
  }
  try {
    await saveConfigToServer(true);
    await api("/api/jobs/folder-migrate", {
      method: "POST",
      body: JSON.stringify({
        paths,
        user_name: userName,
        workers: Number($("#folder-workers").value) || 4,
        albums_from_subfolders: $("#folder-subfolders-albums").checked,
        retry_failed_only: retryFailedOnly,
        share_with: getSelectedShareUsers("folder"),
      }),
    });
  } catch (e) {
    alert(e.message);
  }
}

$("#btn-start-folder").addEventListener("click", () => startFolderJob(false));
$("#btn-retry-folder").addEventListener("click", () => startFolderJob(true));

$("#btn-start-backup").addEventListener("click", async () => {
  const dest = $("#backup-dest").value.trim();
  if (!dest) {
    alert("Choose a destination folder first.");
    return;
  }
  const allMode = getSegmented("backup-albums-mode") !== "select";
  try {
    await saveConfigToServer(true);
    await api("/api/jobs/synology-backup", {
      method: "POST",
      body: JSON.stringify({
        dest,
        all_mode: allMode,
        selected: allMode ? [] : Array.from(state.backupSelectedAlbums),
        owner_only: state.backupOwnerOnly,
        include_timeline: $("#backup-timeline").checked,
      }),
    });
  } catch (e) {
    alert(e.message);
  }
});

// ------------------------------------------------------------------ Backup albums & presets
function renderBackupAlbums() {
  const box = $("#backup-albums-box");
  box.replaceChildren();
  const data = state.backupAlbumsCache;
  if (!data) return;
  const q = $("#backup-album-search").value.trim().toLowerCase();
  for (const [owner, albums] of Object.entries(data.groups || {})) {
    const filtered = albums.filter((a) => !q || a.name.toLowerCase().includes(q));
    if (!filtered.length) continue;
    box.appendChild(el("div", { class: "album-group-title", text: `${owner} (${filtered.length})` }));
    for (const a of filtered) {
      const cb = el("input", { type: "checkbox" });
      cb.checked = state.backupSelectedAlbums.has(a.key);
      cb.addEventListener("change", () => {
        if (cb.checked) state.backupSelectedAlbums.add(a.key);
        else state.backupSelectedAlbums.delete(a.key);
        $("#backup-sel-count").textContent = `${state.backupSelectedAlbums.size} selected`;
      });
      box.appendChild(
        el("label", { class: "album-row" }, [
          el("span", { class: "check-row" }, [cb, el("span", { text: a.name })]),
          el("span", { class: "muted", text: `${a.item_count} items` }),
        ])
      );
    }
  }
  $("#backup-sel-count").textContent = `${state.backupSelectedAlbums.size} selected`;
}

$("#btn-load-backup-albums").addEventListener("click", async () => {
  const box = $("#backup-albums-box");
  box.replaceChildren(el("p", { class: "muted", text: "Loading Synology albums…" }));
  try {
    await saveConfigToServer(true);
    state.backupAlbumsCache = await api("/api/synology/albums?accounts_key=backup_accounts");
    renderBackupAlbums();
  } catch (e) {
    box.replaceChildren(el("p", { class: "c-red", text: e.message }));
  }
});
$("#backup-album-search").addEventListener("input", renderBackupAlbums);
$("#btn-backup-check-all").addEventListener("click", () => {
  if (!state.backupAlbumsCache) return;
  Object.values(state.backupAlbumsCache.groups || {}).flat().forEach((a) => state.backupSelectedAlbums.add(a.key));
  renderBackupAlbums();
});
$("#btn-backup-uncheck-all").addEventListener("click", () => {
  state.backupSelectedAlbums.clear();
  renderBackupAlbums();
});

async function loadBackupPresets() {
  const data = await api("/api/backup/presets");
  state.backupPresets = data.presets || [];
  const sel = $("#backup-preset-select");
  sel.replaceChildren(el("option", { value: "", text: "-- Select a saved preset --" }));
  for (const p of state.backupPresets) {
    const cnt = p.all_mode ? "all albums" : `${(p.selected_albums || []).length} album(s)`;
    sel.appendChild(el("option", { value: p.name, text: `${p.name} (${cnt})` }));
  }
}

$("#backup-preset-select").addEventListener("change", (e) => {
  const p = state.backupPresets.find((x) => x.name === e.target.value);
  if (!p) return;
  $("#backup-dest").value = p.dest || "";
  setSegmented("backup-albums-mode", p.all_mode ? "all" : "select");
  $("#backup-albums-card").classList.toggle("hidden", Boolean(p.all_mode));
  setSegmented("backup-owner-mode", p.owner_only ? "owner" : "all");
  state.backupOwnerOnly = Boolean(p.owner_only);
  $("#backup-timeline").checked = Boolean(p.include_timeline);
  state.backupSelectedAlbums = new Set(p.selected_albums || []);
  $("#backup-sel-count").textContent = `${state.backupSelectedAlbums.size} selected`;
  if (state.backupAlbumsCache) renderBackupAlbums();
});

$("#btn-save-preset").addEventListener("click", async () => {
  const name = window.prompt("Preset name (e.g. Family albums):");
  if (!name || !name.trim()) return;
  const allMode = getSegmented("backup-albums-mode") !== "select";
  try {
    await api("/api/backup/presets", {
      method: "POST",
      body: JSON.stringify({
        name: name.trim(),
        dest: $("#backup-dest").value.trim(),
        all_mode: allMode,
        selected_albums: Array.from(state.backupSelectedAlbums),
        owner_only: state.backupOwnerOnly,
        include_timeline: $("#backup-timeline").checked,
      }),
    });
    await loadBackupPresets();
    $("#backup-preset-select").value = name.trim();
  } catch (e) {
    alert(`Could not save preset: ${e.message}`);
  }
});

$("#btn-delete-preset").addEventListener("click", async () => {
  const name = $("#backup-preset-select").value;
  if (!name) return;
  if (!window.confirm(`Delete backup preset "${name}"?`)) return;
  try {
    await api(`/api/backup/presets/${encodeURIComponent(name)}`, { method: "DELETE" });
    await loadBackupPresets();
  } catch (e) {
    alert(`Could not delete preset: ${e.message}`);
  }
});

// ------------------------------------------------------------------ Schedule
async function loadSchedule() {
  const s = await api("/api/schedule");
  $("#sched-enabled").checked = Boolean(s.enabled);
  $("#sched-hours").value = String(s.interval_hours || 24);
  const errNote = s.last_error ? ` · last error: ${s.last_error}` : "";
  $("#schedule-status").textContent = s.enabled && s.next_run_at
    ? `Active — next sync at ${new Date(s.next_run_at * 1000).toLocaleTimeString()}${errNote}`
    : "Disabled";
}

$("#btn-save-schedule").addEventListener("click", async () => {
  try {
    const s = await api("/api/schedule", {
      method: "PUT",
      body: JSON.stringify({
        enabled: $("#sched-enabled").checked,
        interval_hours: Number($("#sched-hours").value) || 24,
      }),
    });
    $("#schedule-status").textContent = s.enabled && s.next_run_at
      ? `Active — next sync at ${new Date(s.next_run_at * 1000).toLocaleTimeString()}`
      : "Disabled";
  } catch (e) {
    $("#schedule-status").textContent = `Schedule error: ${e.message}`;
  }
});

$("#btn-pause").addEventListener("click", async () => {
  const paused = $("#btn-pause").dataset.paused === "1";
  try {
    await api(paused ? "/api/jobs/resume" : "/api/jobs/pause", { method: "POST" });
  } catch (e) {
    alert(e.message);
  }
});

$("#btn-stop").addEventListener("click", async () => {
  try {
    await api("/api/jobs/stop", { method: "POST" });
  } catch (e) {
    alert(e.message);
  }
});

const JOB_START_BUTTONS = [
  "#btn-start-syno",
  "#btn-sync-syno",
  "#btn-retry-syno",
  "#btn-start-takeout",
  "#btn-retry-takeout",
  "#btn-start-folder",
  "#btn-retry-folder",
  "#btn-start-backup",
  "#btn-audit-repair",
];

function setJobButtonsDisabled(disabled) {
  for (const sel of JOB_START_BUTTONS) {
    const btn = $(sel);
    if (btn) btn.disabled = Boolean(disabled);
  }
}

function applyJobSnapshot(snap) {
  // Handle incoming 2FA OTP challenges
  const pending = snap.pending_otps || [];
  if (pending.length > 0 && state.activeOtpId !== pending[0].challenge_id) {
    state.activeOtpId = pending[0].challenge_id;
    $("#otp-prompt-text").textContent = `Enter the 6-digit 2FA code for Synology user "${pending[0].username}":`;
    $("#otp-code").value = "";
    if (!$("#dlg-otp").open) $("#dlg-otp").showModal();
    $("#otp-code").focus();
  } else if (pending.length === 0 && $("#dlg-otp").open) {
    state.activeOtpId = null;
    $("#dlg-otp").close();
  }

  const active = Boolean(snap.active);
  setJobButtonsDisabled(active);

  if (!snap.job_id) {
    state.wasJobActive = false;
    return;
  }
  $("#kpi-up").textContent = String(snap.uploaded || 0);
  $("#kpi-linked").textContent = String(snap.linked || 0);
  $("#kpi-dup").textContent = String(snap.duplicate || 0);
  $("#kpi-fail").textContent = String(snap.failed || 0);

  const pct = snap.items_total > 0
    ? Math.min(100, Math.round((snap.items_done / snap.items_total) * 100))
    : (snap.status === "completed" ? 100 : 0);
  $("#run-progress").style.width = `${pct}%`;

  const cur = snap.current_album ? `${snap.current_album} · ` : "";
  $("#run-status-line").textContent =
    `${cur}[${snap.status}] Albums ${snap.albums_done}/${snap.albums_total} · ` +
    `Items ${snap.items_done}/${snap.items_total} · ` +
    `Elapsed ${fmtDuration(snap.elapsed_seconds)} · ` +
    `ETA ${fmtDuration(snap.eta_seconds)} · ${Math.round(snap.rate_per_minute || 0)}/min`;

  $("#btn-pause").disabled = !active;
  $("#btn-stop").disabled = !active;
  $("#btn-pause").dataset.paused = snap.paused ? "1" : "0";
  $("#btn-pause").textContent = snap.paused ? "Resume" : "Pause";

  const logBox = $("#run-log");
  logBox.textContent = (snap.logs || []).join("\n");
  logBox.scrollTop = logBox.scrollHeight;

  if (state.wasJobActive && !active) {
    refreshSummaryBadges();
  }
  state.wasJobActive = active;
}

function connectSSE() {
  if (state.sse) state.sse.close();
  const es = new EventSource("/api/jobs/stream");
  es.onmessage = (ev) => {
    try {
      applyJobSnapshot(JSON.parse(ev.data));
    } catch {
      // ignore malformed
    }
  };
  es.onerror = async () => {
    try {
      const st = await api("/api/auth/status");
      if (st.auth_required && !st.authenticated) {
        es.close();
        state.sse = null;
        $("#auth-gate").classList.remove("hidden");
        return;
      }
    } catch {
      $("#run-status-line").textContent = "Connection lost — reconnecting to Synmich…";
    }
  };
  state.sse = es;
}

window.addEventListener("pagehide", () => {
  if (state.sse) {
    state.sse.close();
    state.sse = null;
  }
});

// ------------------------------------------------------------------ OTP modal
async function cancelActiveOtp() {
  const cid = state.activeOtpId;
  state.activeOtpId = null;
  if (cid) {
    try {
      await api(`/api/auth/otp/${cid}`, { method: "DELETE" });
    } catch {
      // ignore if already expired
    }
  }
}

$("#otp-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const cid = state.activeOtpId;
  if (!cid) return;
  try {
    await api(`/api/auth/otp/${cid}`, {
      method: "POST",
      body: JSON.stringify({ code: $("#otp-code").value.trim() }),
    });
    state.activeOtpId = null;
    $("#dlg-otp").close();
  } catch (err) {
    alert(`2FA verification error: ${err.message}`);
  }
});

$("#btn-otp-cancel").addEventListener("click", async () => {
  await cancelActiveOtp();
  $("#dlg-otp").close();
});

$("#dlg-otp").addEventListener("cancel", () => {
  cancelActiveOtp();
});

// ------------------------------------------------------------------ Folder browser
async function loadBrowse(path, context = "") {
  const qs = new URLSearchParams();
  if (path) qs.set("path", path);
  if (context) qs.set("context", context);
  const list = $("#browse-list");
  list.replaceChildren(el("div", { class: "hint", text: "Loading directory…" }));
  let data;
  try {
    data = await api(`/api/fs/browse?${qs.toString()}`);
  } catch (e) {
    list.replaceChildren(el("div", { class: "c-red", text: e.message }));
    return;
  }
  state.browsePath = data.path;
  $("#browse-current-path").textContent = data.path;
  $("#browse-free-space").textContent = data.free_gb != null ? `${data.free_gb} GB free` : "";
  $("#btn-browse-up").disabled = !data.parent;
  $("#btn-browse-up").onclick = () => data.parent && loadBrowse(data.parent);

  const rootsEl = $("#browse-roots");
  rootsEl.replaceChildren();
  for (const r of data.roots || []) {
    rootsEl.appendChild(el("button", {
      type: "button",
      class: `chip ${data.path === r.path ? "active" : ""}`,
      text: r.name,
      onclick: () => loadBrowse(r.path),
    }));
  }

  list.replaceChildren();
  for (const d of data.dirs || []) {
    list.appendChild(el("div", {
      class: "browse-item",
      onclick: () => loadBrowse(d.path),
    }, [el("span", { text: `📁 ${d.name}` }), el("span", { class: "muted", text: "dir" })]));
  }
  for (const z of data.zips || []) {
    list.appendChild(el("div", { class: "browse-item" }, [
      el("span", { text: `🗜 ${z.name}` }),
      el("span", { class: "muted", text: fmtBytes(z.size) }),
    ]));
  }
  if (!data.dirs?.length && !data.zips?.length) {
    list.appendChild(el("div", { class: "hint", text: "Empty directory." }));
  }
}

function openBrowse(initialPath, context, onChoose) {
  state.browseCallback = onChoose;
  loadBrowse(initialPath, context);
  $("#dlg-browse").showModal();
}

$("#btn-browse-choose").addEventListener("click", () => {
  if (state.browseCallback) state.browseCallback(state.browsePath, $("#browse-free-space").textContent);
  $("#dlg-browse").close();
});

$("#btn-browse-takeout").addEventListener("click", () => {
  openBrowse($("#takeout-path").value.trim(), "takeout", (p) => {
    if (!state.takeoutPaths.includes(p)) state.takeoutPaths.push(p);
    $("#takeout-path").value = "";
    renderPathChips("takeout");
  });
});
$("#btn-browse-folder").addEventListener("click", () => {
  openBrowse($("#folder-path").value.trim(), "folder", (p) => {
    if (!state.folderPaths.includes(p)) state.folderPaths.push(p);
    $("#folder-path").value = "";
    renderPathChips("folder");
  });
});
$("#btn-browse-backup").addEventListener("click", () => {
  openBrowse($("#backup-dest").value.trim(), "backup", (p, free) => {
    $("#backup-dest").value = p;
    $("#backup-space").textContent = free ? `Free space: ${free}` : "";
  });
});

// ------------------------------------------------------------------ Info modals
function openInfoModal(title, contentNode) {
  $("#dlg-info-title").textContent = title;
  const host = $("#dlg-info-content");
  host.replaceChildren(contentNode);
  $("#dlg-info").showModal();
}

$("#btn-open-stats").addEventListener("click", async () => {
  try {
    const data = await api("/api/state/summary");
    const s = data.summary || {};
    const grid = el("div", { class: "kpi-grid" }, [
      ["Uploaded", s.uploaded],
      ["Linked", s.linked],
      ["Duplicates", s.duplicate],
      ["Unresolved fails", s.unresolved_failed],
      ["Albums done", s.albums_done],
      ["Skipped", s.skipped],
    ].map(([lbl, val]) => el("div", { class: "kpi-card" }, [
      el("strong", { text: String(val || 0) }),
      el("span", { text: lbl }),
    ])));
    openInfoModal("Saved Progress (SQLite)", grid);
  } catch (e) {
    openInfoModal("Saved Progress (SQLite)", el("p", { class: "c-red", text: e.message }));
  }
});

$("#btn-open-doctor").addEventListener("click", async () => {
  openInfoModal("Doctor", el("p", { class: "muted", text: "Running diagnostics…" }));
  try {
    const data = await api("/api/doctor");
    const list = el("div", { class: "stack-sm" });
    for (const c of data.checks || []) {
      list.appendChild(el("div", { class: "album-row" }, [
        el("span", { class: c.ok ? "c-green" : "c-red", text: `${c.ok ? "✓" : "✗"} ${c.name}` }),
        el("span", { class: "muted", text: c.detail }),
      ]));
    }
    $("#dlg-info-content").replaceChildren(list);
  } catch (e) {
    $("#dlg-info-content").replaceChildren(el("p", { class: "c-red", text: e.message }));
  }
});

$("#btn-check-nas").addEventListener("click", async () => {
  openInfoModal("Synology NAS Users", el("p", { class: "muted", text: "Querying DSM…" }));
  try {
    await saveConfigToServer(true);
    const data = await api("/api/nas/users");
    const list = el("div", { class: "stack-sm" });
    if (!data.users?.length) {
      list.appendChild(el("p", { class: "c-amber", text: "No real users found (requires an admin Synology account)." }));
    } else {
      data.users.forEach((u) => list.appendChild(el("div", { class: "album-row", text: u })));
    }
    $("#dlg-info-content").replaceChildren(list);
  } catch (e) {
    $("#dlg-info-content").replaceChildren(el("p", { class: "c-red", text: e.message }));
  }
});

$("#btn-open-reset").addEventListener("click", () => {
  const wrap = el("div", { class: "stack" }, [
    el("p", { class: "muted", text: "No photo is ever touched — this only resets Synmich's own local files." }),
    ...[
      ["progress", "Reset migration progress (SQLite checkpoint)", "btn-amber"],
      ["tokens", "Forget saved 2FA devices", "btn-amber"],
      ["config", "Reset configuration (servers & accounts)", "btn-red"],
      ["everything", "Reset everything", "btn-red"],
    ].map(([scope, label, cls]) =>
      el("button", {
        type: "button",
        class: `btn ${cls} btn-block`,
        text: label,
        onclick: async () => {
          if (!window.confirm(`${label}?`)) return;
          try {
            await api("/api/reset", { method: "POST", body: JSON.stringify({ scope }) });
            await loadConfig();
            await refreshSummaryBadges();
            $("#dlg-info").close();
          } catch (e) {
            alert(`Reset failed: ${e.message}`);
          }
        },
      })
    ),
  ]);
  openInfoModal("Reset", wrap);
});

// Close buttons & backdrop click for all dialogs
$$("dialog.modal").forEach((dlg) => {
  dlg.addEventListener("click", (e) => {
    if (e.target === dlg && dlg.id !== "dlg-otp") dlg.close();
  });
});
$$("[data-close]").forEach((btn) => {
  btn.addEventListener("click", () => btn.closest("dialog")?.close());
});

// Range sliders & buttons
$("#opt-workers").addEventListener("input", (e) => { $("#opt-workers-val").textContent = e.target.value; });
$("#takeout-workers").addEventListener("input", (e) => { $("#takeout-workers-val").textContent = e.target.value; });
$("#folder-workers").addEventListener("input", (e) => { $("#folder-workers-val").textContent = e.target.value; });
$("#btn-add-user").addEventListener("click", () => openUserModal(null));
$("#btn-save-settings").addEventListener("click", () => saveConfigToServer(false));

// Auth login
$("#auth-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("#auth-error").textContent = "";
  try {
    await api("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ password: $("#auth-password").value }),
    });
    $("#auth-gate").classList.add("hidden");
    await boot();
  } catch (err) {
    $("#auth-error").textContent = err.message;
  }
});

$("#btn-quit-server").addEventListener("click", async () => {
  if (!window.confirm("Stop the local Synmich server?")) return;
  try {
    await api("/api/server/shutdown", { method: "POST" });
  } catch {
    // connection may close while shutting down
  }
  $("#run-status-line").textContent = "Synmich server stopped. You can close this browser tab.";
  if (state.sse) state.sse.close();
});

// ------------------------------------------------------------------ bootstrap
async function boot() {
  const health = await api("/api/health");
  $("#app-version").textContent = health.version || "3.0.0";
  $("#btn-quit-server").classList.toggle("hidden", !health.allow_shutdown);
  const auth = await api("/api/auth/status");
  if (auth.auth_required && !auth.authenticated) {
    $("#auth-gate").classList.remove("hidden");
    return;
  }
  $("#auth-gate").classList.add("hidden");
  await loadConfig();
  await loadSchedule();
  await loadBackupPresets();
  await refreshSummaryBadges();
  connectSSE();
}

boot().catch((e) => {
  console.error(e);
  $("#run-status-line").textContent = `Could not connect to Synmich backend: ${e.message}`;
});
