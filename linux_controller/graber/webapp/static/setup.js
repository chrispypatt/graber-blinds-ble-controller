"use strict";
const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];
let authSession = {
  authenticated: false,
  csrf_token: "",
  username: "",
  role: "owner",
  setup_required: false,
};
let state = {
  devices: [],
  adapters: [],
  available_adapters: [],
  groups: [],
  busy: false,
  allow_jog: false,
};
let scanCancelled = false;
let scanOverlayTimer = null;
let scanMonitorActive = false;
let adapterPollRequest = null;
let addingAdapter = false;
const drafts = new Map();
const pendingSaves = new Map();

function escapeHtml(value) {
  const entities = {
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  };
  return String(value ?? "").replace(
    /[&<>"']/g,
    (character) => entities[character],
  );
}
function slug(value) {
  return (
    String(value)
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "_")
      .replace(/^_+|_+$/g, "") || "blind"
  );
}
function toast(message, type = "success", timeout = 4200) {
  const item = document.createElement("div");
  item.className = `toast ${type}`;
  item.textContent = message;
  $("#toasts").append(item);
  setTimeout(() => item.remove(), timeout);
}
function requireAuth(response) {
  if (response.status === 401) {
    window.location.replace("/login");
    throw new Error("Session expired.");
  }
  return response;
}
async function loadAuthSession() {
  const response = requireAuth(await fetch("/api/auth/session"));
  if (!response.ok) throw new Error("Authentication unavailable");
  authSession = await response.json();
  if (authSession.setup_required) window.location.replace("/login");
}
async function api(path, { method = "GET", body } = {}) {
  const response = requireAuth(
    await fetch(path, {
      method,
      headers: {
        ...(method !== "GET" ? { "X-CSRF-Token": authSession.csrf_token } : {}),
        ...(body ? { "Content-Type": "application/json" } : {}),
      },
      body: body ? JSON.stringify(body) : undefined,
    }),
  );
  const text = await response.text();
  let value = {};
  try {
    value = text ? JSON.parse(text) : {};
  } catch {
    value = { error: text };
  }
  if (!response.ok)
    throw new Error(
      value.error || text || `Request failed (${response.status})`,
    );
  return value;
}
function setConnection(kind, label) {
  const pill = $("#connectionStatus");
  pill.className = `status-pill ${kind}`;
  pill.innerHTML = `<i></i>${escapeHtml(label)}`;
}
function adapterLabel(id) {
  if (!id) return "Automatic";
  const index = state.adapters.findIndex((item) => item.id === id);
  const item = state.adapters[index];
  return item
    ? `Adapter ${String.fromCharCode(65 + index)} · USB ${item.usb_path || "external"}${item.powered ? "" : " (unavailable)"}`
    : id;
}
function setAdapterOptions(select, selected) {
  const options = [
    new Option("Automatic", ""),
    ...state.adapters.map((adapter) => {
      const option = new Option(adapterLabel(adapter.id), adapter.id);
      option.disabled = !adapter.powered && adapter.id !== selected;
      return option;
    }),
  ];
  if (selected && !state.adapters.some((adapter) => adapter.id === selected)) {
    options.push(new Option(`${selected} (unavailable)`, selected));
  }
  select.replaceChildren(...options);
  select.value = selected || "";
}
function groupName(id) {
  return (
    state.groups.find((item) => item.id === id)?.name ||
    String(id)
      .replaceAll("_", " ")
      .replace(/\b\w/g, (letter) => letter.toUpperCase())
  );
}
function addGroupChip(container, id, name, card, key) {
  if ([...container.children].some((chip) => chip.dataset.groupId === id))
    return false;
  const chip = document.createElement("span");
  chip.className = "group-chip";
  chip.dataset.groupId = id;
  chip.dataset.groupName = name;
  chip.append(document.createTextNode(name));
  const remove = document.createElement("button");
  remove.type = "button";
  remove.textContent = "×";
  remove.setAttribute("aria-label", `Remove ${name}`);
  remove.addEventListener("click", () => {
    chip.remove();
    markDirty(key, card);
  });
  chip.append(remove);
  container.append(chip);
  return true;
}
async function loadState() {
  try {
    state = await api("/api/state");
    render();
    if (state.scan?.active) resumeScan(state.scan);
    return true;
  } catch (error) {
    setConnection("error", "Unavailable");
    return false;
  }
}

function updateProgress() {
  const found = state.devices.length;
  const configured = state.devices.filter((d) => d.configured).length;
  const included = state.devices.filter((d) => d.enabled).length;
  $("#foundCount").textContent = found;
  $("#configuredCount").textContent = configured;
  $("#adapterCount").textContent = state.adapters.filter(
    (a) => a.powered,
  ).length;
  $("#deviceSummary").textContent = state.loaded_saved_devices
    ? `${state.loaded_saved_devices} blinds loaded from saved configuration`
    : found
      ? `${configured} of ${found} configured`
      : "Run a scan to begin.";
  $("#reviewTitle").textContent = included
    ? `${included} blind${included === 1 ? "" : "s"} selected`
    : "No blinds selected";
  $("#reviewCopy").textContent = `${configured} configured`;
  $("#setupReviewButton").disabled =
    !included || state.busy || addingAdapter || !state.can_export;
  $$("#scanButton,#clearScanButton").forEach((button) =>
    button.classList.toggle("is-hidden", found === 0),
  );
}

function deviceCard(device) {
  const card = $("#deviceCardTemplate").content.firstElementChild.cloneNode(true);
  card.classList.toggle("configured", device.configured);
  card.dataset.key = device.key;
  const bottom = device.bottom_position;
  card.querySelector(".device-icon").style.setProperty("--shade-height", `${Math.max(8, 100 - (bottom ?? 50))}%`);
  card.querySelector("h3").textContent = device.name;
  card.querySelector(".device-title p").textContent =
    device.rssi_median == null
      ? device.loaded_from_disk
        ? "Loaded from saved configuration"
        : "Signal unavailable"
      : `${device.advertised_name} · ${Math.round(device.rssi_median)} dBm`;
  const badge = card.querySelector(".badge");
  badge.classList.toggle("ready", device.configured);
  badge.textContent = device.configured ? "Configured" : "Needs setup";
  card.querySelector("[data-rail=bottom] small").textContent = device.dual_rail ? "Bottom rail" : "Position";
  card.querySelector("[data-rail=bottom] strong").textContent = bottom == null ? "Unknown" : `${bottom}%`;
  const topRail = card.querySelector("[data-rail=top]");
  if (device.dual_rail && device.top_position != null) {
    topRail.querySelector("strong").textContent = `${device.top_position}%`;
  } else {
    topRail.remove();
  }
  const enabled = card.querySelector("[data-field=enabled]");
  enabled.checked = device.enabled;
  enabled.setAttribute("aria-label", `Set up ${device.name}`);
  const dualRail = card.querySelector("[data-field=dual_rail]");
  dualRail.checked = device.dual_rail;
  dualRail.setAttribute("aria-label", `${device.name} is a TDBU blind`);
  if (device.has_access_code) card.querySelector(".credential-note").remove();
  card.querySelector(".dirty-note").textContent = drafts.has(device.key)
    ? "Unsaved changes"
    : device.configured ? "Saved" : "";
  card.querySelector(".identify").disabled = !(
    state.allow_jog &&
    device.bottom_raw != null &&
    device.has_access_code &&
    !state.busy &&
    state.adapters.some(
      (adapter) => adapter.id === device.preferred_adapter && adapter.powered,
    )
  );
  const adapterSelect = card.querySelector("[data-field=preferred_adapter]");
  setAdapterOptions(adapterSelect, device.preferred_adapter);
  adapterSelect.addEventListener("blur", () => {
    if (adapterSelect.dataset.refreshAdapters) {
      delete adapterSelect.dataset.refreshAdapters;
      setAdapterOptions(adapterSelect, adapterSelect.value);
    }
  });
  const form = card.querySelector("form");
  const name = form.querySelector("[data-field=name]");
  const id = form.querySelector("[data-field=id]");
  const groupInput = form.querySelector("[data-group-input]");
  const groupChips = form.querySelector("[data-group-chips]");
  const groupMenu = form.querySelector("[data-group-menu]");
  const groupPicker = form.querySelector(".group-picker");
  name.value = device.name;
  id.value = device.id;
  groupInput.id = `group-input-${device.key}`;
  groupMenu.id = `group-menu-${device.key}`;
  groupInput.setAttribute("aria-controls", groupMenu.id);
  groupInput.setAttribute("aria-label", `Add a group for ${device.name}`);
  (device.groups || []).forEach((groupId) =>
    addGroupChip(groupChips, groupId, groupName(groupId), card, device.key),
  );
  const closeGroups = () => {
    groupMenu.classList.add("is-hidden");
    groupInput.setAttribute("aria-expanded", "false");
  };
  const addGroup = () => {
    const friendly = groupInput.value.trim().replace(/\s+/g, " ");
    if (!friendly || !/[a-z0-9]/i.test(friendly)) return false;
    const groupId = slug(friendly);
    const existing = state.groups.find((group) => group.id === groupId);
    const displayName = existing?.name || friendly;
    if (!existing) state.groups.push({ id: groupId, name: displayName });
    const added = addGroupChip(
      groupChips,
      groupId,
      displayName,
      card,
      device.key,
    );
    groupInput.value = "";
    closeGroups();
    if (added) markDirty(device.key, card);
    return added;
  };
  const renderGroupMenu = () => {
    const query = groupInput.value.trim().toLowerCase();
    const selected = new Set(
      [...groupChips.children].map((chip) => chip.dataset.groupId),
    );
    const choices = state.groups.filter(
      (group) =>
        !selected.has(group.id) &&
        (!query || group.name.toLowerCase().includes(query)),
    );
    groupMenu.innerHTML = "";
    choices.forEach((group) => {
      const option = document.createElement("button");
      option.type = "button";
      option.setAttribute("role", "option");
      option.textContent = group.name;
      option.addEventListener("click", () => {
        groupInput.value = group.name;
        addGroup();
      });
      groupMenu.append(option);
    });
    groupMenu.classList.toggle("is-hidden", choices.length === 0);
    groupInput.setAttribute("aria-expanded", String(choices.length > 0));
  };
  form.querySelector(".browse-groups").addEventListener("click", () => {
    if (groupMenu.classList.contains("is-hidden")) {
      groupInput.value = "";
      renderGroupMenu();
      groupInput.focus();
    } else closeGroups();
  });
  form.querySelector(".add-group").addEventListener("click", addGroup);
  groupInput.addEventListener("input", renderGroupMenu);
  groupInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      addGroup();
    } else if (event.key === "Escape") closeGroups();
  });
  groupPicker.addEventListener("focusout", () =>
    setTimeout(() => {
      if (!groupPicker.contains(document.activeElement)) {
        if (groupInput.value.trim()) addGroup();
        else closeGroups();
      }
    }, 0),
  );
  name.addEventListener("input", () => {
    id.value = slug(name.value);
    markDirty(device.key, card);
  });
  form
    .querySelectorAll("input:not([readonly]):not([data-group-input]),select")
    .forEach((input) =>
      input.addEventListener("change", () => markDirty(device.key, card)),
    );
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (groupInput.value.trim()) addGroup();
    if (!drafts.has(device.key)) markDirty(device.key, card);
    saveDevice(device.key);
  });
  card
    .querySelector(".identify")
    .addEventListener("click", () => identifyDevice(device, card));
  return card;
}
function markDirty(key, card) {
  const values = valuesFrom(card);
  const device = state.devices.find((item) => item.key === key);
  if (device) {
    device.name = values.name || device.name;
    device.groups = values.groups.map(slug);
    device.preferred_adapter = values.preferred_adapter;
    device.enabled = values.enabled;
    device.dual_rail = values.dual_rail;
  }
  const previous = drafts.get(key);
  if (previous) clearTimeout(previous.timer);
  card.querySelector(".dirty-note").textContent = "Unsaved changes";
  const timer = setTimeout(() => saveDevice(key), 400);
  drafts.set(key, { values, timer });
}
function valuesFrom(card) {
  const get = (name) => card.querySelector(`[data-field=${name}]`);
  return {
    name: get("name").value.trim(),
    groups: [...card.querySelectorAll(".group-chip")].map(
      (chip) => chip.dataset.groupName,
    ),
    preferred_adapter: get("preferred_adapter").value,
    enabled: get("enabled").checked,
    dual_rail: get("dual_rail").checked,
  };
}
function saveDevice(key) {
  const draft = drafts.get(key);
  if (!draft) return;
  clearTimeout(draft.timer);
  const previous = pendingSaves.get(key);
  if (previous?.draft === draft) return previous.promise;
  const promise = (previous?.promise ?? Promise.resolve())
    .then(() => writeDraft(key, draft))
    .finally(() => {
      if (pendingSaves.get(key)?.promise === promise) pendingSaves.delete(key);
    });
  pendingSaves.set(key, { draft, promise });
  return promise;
}

async function writeDraft(key, draft) {
  // While queued, a more recent edit may have replaced this draft.
  if (drafts.get(key) !== draft) return;
  const card = () => $$(".device-card").find((item) => item.dataset.key === key);
  const note = card()?.querySelector(".dirty-note");
  if (note) note.textContent = "Saving…";
  try {
    const result = await api(`/api/devices/${key}/configure`, {
      method: "POST",
      body: draft.values,
    });
    if (Array.isArray(result.groups)) {
      for (const group of result.groups) {
        if (!state.groups.some((item) => item.id === group.id)) state.groups.push(group);
      }
    }
    if (drafts.get(key) !== draft) return;
    const device = state.devices.find((item) => item.key === key);
    if (device) Object.assign(device, result.device);
    drafts.delete(key);
    const visible = card();
    if (visible) {
      visible.classList.add("configured");
      visible.querySelector(".badge").classList.add("ready");
      visible.querySelector(".badge").textContent = "Configured";
      visible.querySelector(".dirty-note").textContent = "Saved";
    }
    updateProgress();
  } catch (error) {
    if (drafts.get(key) !== draft) return;
    const currentNote = card()?.querySelector(".dirty-note");
    if (currentNote) currentNote.textContent = "Save failed";
    toast(error.message, "error");
  }
}
async function flushSaves() {
  while (drafts.size) {
    const batch = [...drafts.entries()];
    await Promise.all(batch.map(([key]) => saveDevice(key)));
    if (batch.some(([key, draft]) => drafts.get(key) === draft)) {
      throw new Error("Some blind changes could not be saved. Review the errors and try again.");
    }
  }
}
async function identifyDevice(device, card) {
  if (
    !confirm(
      `Jog ${device.name} by 5% and return it to its original position? Stay in the room and watch the blind.`,
    )
  )
    return;
  try {
    await flushSaves();
  } catch (error) {
    toast(error.message, "error");
    return;
  }
  try {
    state.busy = true;
    render();
    setConnection("busy", "Jog in progress");
    const result = await api(`/api/devices/${device.key}/jog`, {
      method: "POST",
      body: {},
    });
    toast(
      result.restored
        ? "Blind identified and original position restored."
        : "Jog completed, but restoration was not confirmed.",
      result.restored ? "success" : "error",
      6500,
    );
  } catch (error) {
    toast(error.message, "error", 6500);
  } finally {
    state.busy = false;
    await loadState({ quiet: true });
  }
}

function renderDevices() {
  const query = $("#searchInput").value.trim().toLowerCase();
  const filter = $("#filterSelect").value;
  const visible = state.devices.filter((device) => {
    const matches =
      !query ||
      `${device.name} ${device.id} ${device.advertised_name}`
        .toLowerCase()
        .includes(query);
    const filtered =
      filter === "all" ||
      (filter === "needs_setup" && !device.configured) ||
      (filter === "configured" && device.configured) ||
      (filter === "included" && device.enabled);
    return matches && filtered;
  });
  const grid = $("#deviceGrid");
  grid.innerHTML = "";
  visible.forEach((device) => grid.append(deviceCard(device)));
  $("#emptyState").classList.toggle("is-hidden", state.devices.length > 0);
  grid.classList.toggle("is-hidden", state.devices.length === 0);
  if (state.devices.length && !visible.length)
    grid.innerHTML =
      '<div class="empty-state"><h3>No matching blinds</h3><p>Try a different search or filter.</p></div>';
}
function hasPoweredAdapter() {
  return state.adapters.some((adapter) => adapter.powered);
}
function adapterBusy() {
  return state.busy || scanOverlayTimer !== null || addingAdapter;
}

function renderAdapterList() {
  const list = $("#setupAdapterList");
  const available = state.available_adapters || [];
  const signature = JSON.stringify([state.adapters, available]);
  if (list.dataset.inventory !== signature) {
    const focusedAdapter = list.contains(document.activeElement)
      ? document.activeElement.dataset.addAdapter
      : null;
    const rows = [
      ...state.adapters.map((adapter) => [adapter, false]),
      ...available.map((adapter) => [adapter, true]),
    ];
    list.replaceChildren(
      ...rows.map(([adapter, canAdd]) => {
        const row = document.createElement("li");
        row.className = "adapter-card setup-adapter-card";
        const details = document.createElement("div");
        const name = document.createElement("strong");
        name.textContent = adapter.product || "USB Bluetooth adapter";
        const location = document.createElement("p");
        location.textContent = canAdd
          ? `USB ${adapter.usb_path || "external"} · Ready to add`
          : adapterLabel(adapter.id);
        details.append(name, location);
        row.append(details);
        if (canAdd) {
          const button = document.createElement("button");
          button.type = "button";
          button.className = "button secondary compact";
          button.dataset.addAdapter = adapter.id;
          button.textContent = "Add adapter";
          button.setAttribute(
            "aria-label",
            `Add adapter at USB ${adapter.usb_path || "external"}`,
          );
          button.addEventListener("click", () => addAdapter(adapter.id));
          row.append(button);
        }
        return row;
      }),
    );
    list.dataset.inventory = signature;
    const empty = $("#setupAdapterEmpty");
    empty.classList.toggle("is-hidden", rows.length > 0);
    empty.textContent = "No powered USB Bluetooth adapters detected.";
    if (focusedAdapter) {
      const replacement = [...list.querySelectorAll("[data-add-adapter]")].find(
        (button) => button.dataset.addAdapter === focusedAdapter,
      );
      (replacement || $("#setupAdaptersTitle")).focus();
    }
  }
  list
    .querySelectorAll("[data-add-adapter]")
    .forEach((button) => (button.disabled = adapterBusy()));
}

function applyAdapterInventory(inventory) {
  const adaptersChanged =
    JSON.stringify(state.adapters) !== JSON.stringify(inventory.adapters);
  state.adapters = inventory.adapters;
  state.available_adapters = inventory.available_adapters;
  state.missing_adapters = inventory.missing_adapters;
  state.can_export = inventory.can_export;
  renderAdapterStatus();
  if (!state.busy && scanOverlayTimer === null) {
    setConnection(
      hasPoweredAdapter() ? "online" : "error",
      hasPoweredAdapter() ? "Ready" : "Bluetooth unavailable",
    );
  }
  updateProgress();
  if (adaptersChanged) {
    $$("#deviceGrid .device-card").forEach((card) => {
      const select = card.querySelector("[data-field=preferred_adapter]");
      if (document.activeElement === select)
        select.dataset.refreshAdapters = "true";
      else setAdapterOptions(select, select.value);
      const device = state.devices.find(
        (item) => item.key === card.dataset.key,
      );
      card.querySelector(".identify").disabled =
        !state.allow_jog ||
        device.bottom_raw == null ||
        !device.has_access_code ||
        state.busy ||
        !state.adapters.some(
          (adapter) => adapter.id === select.value && adapter.powered,
        );
    });
    if ($("#setupReviewModal").open) {
      const filter = $("#reviewFilter");
      if (document.activeElement === filter)
        filter.dataset.refreshAdapters = "true";
      else
        updateReviewFilters(state.devices.filter((device) => device.enabled));
      renderSetupReview();
    }
  }
}

function pollAdapters() {
  if (document.hidden || adapterBusy() || adapterPollRequest) return;
  adapterPollRequest = api("/api/adapters")
    .then((inventory) => {
      if (!adapterBusy()) applyAdapterInventory(inventory);
    })
    .catch(() => {
      // Keep the last working inventory through a transient discovery failure.
    })
    .finally(() => (adapterPollRequest = null));
}

async function addAdapter(id) {
  if (adapterBusy()) return;
  const hadFocus = document.activeElement.dataset.addAdapter === id;
  addingAdapter = true;
  renderAdapterStatus();
  updateProgress();
  try {
    await adapterPollRequest;
    const inventory = await api(`/api/adapters/${encodeURIComponent(id)}`, {
      method: "POST",
    });
    applyAdapterInventory(inventory);
    if (hadFocus && document.activeElement === document.body)
      $("#setupAdaptersTitle").focus();
    toast("Adapter added. Save setup to keep it.");
  } catch (error) {
    toast(error.message, "error");
  } finally {
    addingAdapter = false;
    renderAdapterStatus();
    updateProgress();
    if (hadFocus && document.activeElement === document.body) {
      const retry = $$("#setupAdapterList [data-add-adapter]").find(
        (button) => button.dataset.addAdapter === id,
      );
      retry?.focus();
    }
  }
}

function renderAdapterStatus() {
  const missing = state.missing_adapters || 0;
  const noAdapters = !hasPoweredAdapter();
  $("#adapterNotice").classList.toggle("is-hidden", !missing && !noAdapters);
  $("#adapterNoticeTitle").textContent =
    noAdapters && !missing
      ? "Add a powered USB Bluetooth adapter"
      : missing === 1
        ? "One configured Bluetooth adapter is unavailable"
        : `${missing} configured Bluetooth adapters are unavailable`;
  $("#adapterNoticeDetail").textContent = missing
    ? "Reconnect or power on the missing adapters to save setup."
    : (state.available_adapters || []).length
      ? "Add an adapter below to scan for blinds."
      : "Connect or power on a USB Bluetooth adapter to scan for blinds.";
  $$("#scanButton,#emptyScanButton").forEach(
    (button) => (button.disabled = noAdapters || adapterBusy()),
  );
  const exit = $("#exitSetupButton");
  exit.classList.toggle("is-hidden", !state.can_exit_setup);
  exit.disabled = adapterBusy();
  renderAdapterList();
}
async function exitSetup() {
  if (
    state.devices.length &&
    !confirm("Exit setup without saving the blind configuration?")
  )
    return;
  const button = $("#exitSetupButton");
  button.disabled = true;
  try {
    await api("/api/portal/control", { method: "POST" });
    window.location.replace("/");
  } catch (error) {
    toast(error.message, "error");
    button.disabled = false;
  }
}
function render() {
  renderAdapterStatus();
  setConnection(
    state.busy ? "busy" : "online",
    state.busy
      ? "Bluetooth busy"
      : hasPoweredAdapter()
        ? "Ready"
        : "Bluetooth unavailable",
  );
  updateProgress();
  renderDevices();
}
function startScanOverlay(duration, remaining = duration) {
  clearInterval(scanOverlayTimer);
  scanCancelled = false;
  const progress = $("#scanProgress");
  const elapsedOffset = Math.max(0, duration - remaining) * 1000;
  const started = performance.now() - elapsedOffset;
  let lastStatus = "";
  $("#scanOverlayTitle").textContent = "Scanning for blinds";
  $("#cancelScanButton").disabled = false;
  $("#cancelScanButton").textContent = "Cancel scan";
  if (!$("#scanOverlay").open) $("#scanOverlay").showModal();
  const update = () => {
    const elapsed = performance.now() - started;
    const secondsLeft = Math.max(
      0,
      Math.ceil((duration * 1000 - elapsed) / 1000),
    );
    const percent = Math.min(100, (elapsed / (duration * 1000)) * 100);
    const label = secondsLeft ? `${secondsLeft}s` : "Finishing…";
    $("#scanCountdown").textContent = label;
    $("#scanProgressFill").style.width = `${percent}%`;
    progress.setAttribute("aria-valuenow", String(Math.round(percent)));
    if (label !== lastStatus) {
      setConnection(
        "busy",
        secondsLeft ? `Scanning · ${label}` : "Finishing scan",
      );
      lastStatus = label;
    }
  };
  update();
  scanOverlayTimer = setInterval(update, 250);
  renderAdapterStatus();
}
function stopScanOverlay() {
  clearInterval(scanOverlayTimer);
  scanOverlayTimer = null;
  $("#scanOverlay").close();
  renderAdapterStatus();
  $("#scanProgressFill").style.width = "0%";
  $("#scanProgress").setAttribute("aria-valuenow", "0");
}
async function scan() {
  const seconds = Math.max(
    3,
    Math.min(60, Number($("#scanSeconds").value) || 12),
  );
  try {
    await flushSaves();
  } catch (error) {
    toast(error.message, "error");
    return;
  }
  startScanOverlay(seconds);
  try {
    const result = await api("/api/scan", {
      method: "POST",
      body: { seconds },
    });
    state = result;
    render();
    if (!(scanCancelled || result.cancelled))
      toast(
        `Found ${state.devices.length} nearby blind${state.devices.length === 1 ? "" : "s"}.`,
      );
  } catch (error) {
    if (!scanCancelled) {
      toast(error.message, "error");
      setConnection("error", "Scan failed");
    }
  } finally {
    stopScanOverlay();
  }
}
async function resumeScan(scanInfo) {
  if (scanMonitorActive) return;
  scanMonitorActive = true;
  startScanOverlay(
    Math.max(1, Number(scanInfo.duration_s) || 1),
    Math.max(0, Number(scanInfo.remaining_s) || 0),
  );
  try {
    while (true) {
      await new Promise((resolve) => setTimeout(resolve, 750));
      const current = await api("/api/state");
      if (!current.scan?.active) {
        state = current;
        render();
        break;
      }
    }
  } catch (error) {
    if (!scanCancelled) toast(error.message, "error");
  } finally {
    scanMonitorActive = false;
    stopScanOverlay();
  }
}
async function cancelScan() {
  if (!$("#scanOverlay").open || scanCancelled) return;
  scanCancelled = true;
  const button = $("#cancelScanButton");
  button.disabled = true;
  button.textContent = "Stopping…";
  $("#scanOverlayTitle").textContent = "Stopping scan";
  try {
    await api("/api/scan/cancel", { method: "POST", body: {} });
  } catch (error) {
    scanCancelled = false;
    button.disabled = false;
    button.textContent = "Cancel scan";
    $("#scanOverlayTitle").textContent = "Scanning for blinds";
    toast(error.message, "error");
  }
}
async function clearScan() {
  if (!confirm("Clear scan results and reload the saved configuration?"))
    return;
  const button = $("#clearScanButton");
  button.disabled = true;
  try {
    await flushSaves();
    state = await api("/api/scan/clear", { method: "POST", body: {} });
    render();
    toast(
      state.loaded_saved_devices
        ? "Saved configuration reloaded."
        : "Scan cleared.",
    );
  } catch (error) {
    toast(error.message, "error");
  } finally {
    button.disabled = false;
  }
}
function reviewFields(device) {
  const adapterId = device.preferred_adapter || "";
  const groups = (device.groups || []).map((id) => [
    `group:${id}`,
    groupName(id),
  ]);
  const type = device.dual_rail ? "TDBU" : "Single rail";
  return {
    adapter: [[`adapter:${adapterId}`, adapterLabel(adapterId)]],
    group: groups.length ? groups : [["group:", "Individual only"]],
    type: [[`type:${type}`, type]],
  };
}

function updateReviewFilters(devices) {
  const filter = $("#reviewFilter");
  const selected = filter.value;
  filter.replaceChildren(new Option("All blinds", ""));
  for (const [field, label] of [
    ["adapter", "Bluetooth adapters"],
    ["group", "Blind groups"],
    ["type", "Blind types"],
  ]) {
    const options = new Map(
      devices.flatMap((device) => reviewFields(device)[field]),
    );
    if (!options.size) continue;
    const group = document.createElement("optgroup");
    group.label = label;
    for (const [value, name] of [...options].sort((a, b) =>
      a[1].localeCompare(b[1]),
    )) {
      group.append(new Option(name, value));
    }
    filter.append(group);
  }
  if ([...filter.options].some((option) => option.value === selected))
    filter.value = selected;
}

function renderSetupReview() {
  const grouping = $("#reviewGrouping").value;
  const filter = $("#reviewFilter").value;
  const query = $("#reviewSearch").value.trim().toLowerCase();
  const selected = state.devices.filter((device) => device.enabled);
  const matching = selected
    .filter(
      (device) =>
        !query || `${device.name} ${device.id}`.toLowerCase().includes(query),
    )
    .filter(
      (device) =>
        !filter ||
        Object.values(reviewFields(device))
          .flat()
          .some(([value]) => value === filter),
    )
    .sort((a, b) => a.name.localeCompare(b.name) || a.id.localeCompare(b.id));
  const sections = new Map();
  for (const device of matching) {
    const fields = reviewFields(device);
    for (const [key, label] of fields[grouping] || [["", ""]]) {
      if (!sections.has(key)) sections.set(key, { label, devices: [] });
      sections.get(key).devices.push({ device, fields });
    }
  }
  const count = selected.length;
  const blinds = `${count} selected blind${count === 1 ? "" : "s"}`;
  $("#reviewCount").textContent =
    filter || query
      ? `Showing ${matching.length} of ${blinds}. Save setup includes all selected blinds.`
      : blinds;
  $("#setupReview").innerHTML = matching.length
    ? [...sections.values()]
        .sort((a, b) => a.label.localeCompare(b.label))
        .map(
          ({ label, devices }) => `<section class="review-group">
      ${label ? `<h3>${escapeHtml(label)}</h3>` : ""}
      <ul>${devices
        .map(
          ({ device, fields }) => `<li class="review-shade">
        <div><strong>${escapeHtml(device.name)}</strong><small>${escapeHtml(device.id)}</small></div>
        <span>${escapeHtml(fields.group.map(([, name]) => name).join(", "))}</span>
        <span>${escapeHtml(fields.type[0][1])}${grouping === "adapter" ? "" : ` · ${escapeHtml(fields.adapter[0][1])}`}</span>
      </li>`,
        )
        .join("")}</ul>
    </section>`,
        )
        .join("")
    : '<p class="review-no-results">No blinds match these filters.</p>';
}

async function reviewSetup() {
  try {
    await flushSaves();
  } catch (error) {
    toast(error.message, "error");
    return;
  }
  $("#reviewGrouping").value = "adapter";
  $("#reviewFilter").value = "";
  $("#reviewSearch").value = "";
  updateReviewFilters(state.devices.filter((device) => device.enabled));
  renderSetupReview();
  $("#setupReviewError").textContent = "";
  if (!$("#setupReviewModal").open) $("#setupReviewModal").showModal();
}
async function saveSetup() {
  const button = $("#confirmSetup");
  button.disabled = true;
  button.textContent = "Saving…";
  $("#setupReviewError").textContent = "";
  try {
    await flushSaves();
    const result = await api("/api/export", { method: "POST", body: {} });
    if (result.mode === "control") {
      button.textContent = "Opening controls…";
      window.location.replace("/");
      return;
    }
    $("#setupReviewModal").close();
    toast("Setup saved.", "success");
  } catch (error) {
    $("#setupReviewError").textContent = error.message;
  } finally {
    button.disabled = false;
    button.textContent = "Save setup";
  }
}

function openAccount() {
  const recovery = authSession.role === "recovery";
  $("#accountName").textContent = recovery
    ? `${authSession.username} · Recovery`
    : authSession.username;
  $("#passwordError").textContent = "";
  $("#ownerAccountError").textContent = "";
  $("#passwordForm").reset();
  $("#ownerAccountForm").reset();
  $("#passwordForm").classList.toggle("is-hidden", recovery);
  $("#ownerAccountForm").classList.toggle("is-hidden", !recovery);
  $("#accountModal").showModal();
  $(recovery ? "#ownerUsername" : "#currentPassword").focus();
}
async function changePassword(event) {
  event.preventDefault();
  const current = $("#currentPassword").value,
    newPassword = $("#newPassword").value,
    confirmation = $("#confirmPassword").value,
    error = $("#passwordError");
  error.textContent = "";
  if (newPassword !== confirmation) {
    error.textContent = "Passwords do not match.";
    return;
  }
  const button = event.submitter;
  button.disabled = true;
  try {
    const result = await api("/api/auth/password", {
      method: "POST",
      body: { current_password: current, new_password: newPassword },
    });
    if (result.csrf_token) authSession = result;
    $("#accountModal").close();
    toast("Password changed.");
  } catch (reason) {
    error.textContent = reason.message;
  } finally {
    button.disabled = false;
  }
}
async function saveOwner(event) {
  event.preventDefault();
  const username = $("#ownerUsername").value.trim(),
    password = $("#ownerPassword").value,
    confirmation = $("#ownerPasswordConfirm").value,
    error = $("#ownerAccountError");
  error.textContent = "";
  if (password !== confirmation) {
    error.textContent = "Passwords do not match.";
    return;
  }
  const button = event.submitter;
  button.disabled = true;
  try {
    const result = await api("/api/auth/account", {
      method: "POST",
      body: { username, password },
    });
    if (result.csrf_token) authSession = result;
    $("#accountModal").close();
    toast("Owner saved.");
  } catch (reason) {
    error.textContent = reason.message;
  } finally {
    button.disabled = false;
  }
}
async function logout() {
  const button = $("#logoutButton");
  button.disabled = true;
  try {
    await flushSaves();
  } catch (reason) {
    toast(reason.message, "error");
  }
  try {
    await api("/api/auth/logout", { method: "POST", body: {} });
  } finally {
    window.location.replace("/login");
  }
}

$("#exitSetupButton").addEventListener("click", exitSetup);
$("#setupHelpButton").addEventListener("click", () =>
  $("#setupHelpModal").showModal(),
);
$("#accountButton").addEventListener("click", openAccount);
$("#passwordForm").addEventListener("submit", changePassword);
$("#ownerAccountForm").addEventListener("submit", saveOwner);
$("#logoutButton").addEventListener("click", logout);
$("#scanButton").addEventListener("click", scan);
$("#emptyScanButton").addEventListener("click", scan);
$("#cancelScanButton").addEventListener("click", cancelScan);
$("#clearScanButton").addEventListener("click", clearScan);
$("#searchInput").addEventListener("input", renderDevices);
$("#filterSelect").addEventListener("change", renderDevices);
$("#setupReviewButton").addEventListener("click", reviewSetup);
$("#confirmSetup").addEventListener("click", saveSetup);
$$("[data-close-modal]").forEach((button) =>
  button.addEventListener("click", () =>
    button.closest("dialog").close(),
  ),
);
$$(".modal-backdrop").forEach((modal) =>
  modal.addEventListener("click", (event) => {
    if (event.target === modal) modal.close();
  }),
);
$("#scanOverlay").addEventListener("cancel", (event) => {
  event.preventDefault();
  cancelScan();
});
loadAuthSession()
  .then(loadState)
  .then((loaded) => {
    if (!loaded) return;
    setInterval(pollAdapters, 5000);
    document.addEventListener("visibilitychange", pollAdapters);
  })
  .catch(() => setConnection("error", "Unavailable"));
$("#reviewGrouping").addEventListener("change", renderSetupReview);
$("#reviewFilter").addEventListener("change", renderSetupReview);
$("#reviewFilter").addEventListener("blur", (event) => {
  if (!event.currentTarget.dataset.refreshAdapters) return;
  delete event.currentTarget.dataset.refreshAdapters;
  updateReviewFilters(state.devices.filter((device) => device.enabled));
  renderSetupReview();
});
$("#reviewSearch").addEventListener("input", renderSetupReview);
