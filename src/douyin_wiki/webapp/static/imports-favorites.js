(() => {
  "use strict";
  const D = window.Douku;
  if (!D) return;
  const $ = (id) => document.getElementById("favorites-" + id);
  const view = D.$("imports-favorites-view");
  if (!view) return;
  const base = "/api/favorites/imports", node = D.node;
  const ongoing = new Set(["queued", "inventorying", "dispatching", "monitoring"]);
  D.bindCheckList($("items"));
  let jobId = null, current = null, page = 1, busy = false, generation = 0;
  let pollTimer = null, elapsedTimer = null, searchTimer = null, saveTimer = null;
  let saving = null, saveError = false, loadedFilters = null;
  const pending = new Map();
  let routeVersion = 0, activeRun = null;
  function isDisplayed(target) {
    return active() && location.pathname === "/imports/favorites" && target && target === jobId &&
      current?.job_id === target && new URLSearchParams(location.search).get("job") === target;
  }
  function batchLabel() {
    return [formatTime(current.created_at), current.nickname, (current.summary?.discovered || 0) + " 件",
      "批次 " + jobId.slice(-8)].filter(Boolean).join(" · ");
  }

  async function request(path, body) {
    return D.api(path, body === undefined ? {} : {
      method: "POST", body: JSON.stringify(body),
    });
  }
  function active() { return !view.classList.contains("hidden"); }
  function stopPolling() { clearTimeout(pollTimer); pollTimer = null; }
  function canSelect() {
    return isDisplayed(jobId) && current.status === "needs_selection" && !current.directory_only && !current.confirmed && !current.cancel_requested;
  }
  function legacy(data) {
    return (data?.warnings || []).some((warning) => String(warning).includes("无法确认收藏夹目录分页结束"));
  }
  function updateJobAddress() {
    if (!active() || location.pathname !== "/imports/favorites") return;
    const url = new URL(location.href);
    if (jobId) url.searchParams.set("job", jobId);
    else url.searchParams.delete("job");
    window.history.replaceState(window.history.state, "", url);
  }
  function selectedCount() {
    let count = Number(current?.summary?.selected || 0);
    for (const change of pending.values()) count += Number(change.selected) - Number(change.previous);
    return Math.max(0, count);
  }
  function selectionStatus() {
    const imported = current?.summary?.in_library ?? current?.summary?.imported ?? 0;
    $("selected-count").textContent = (current?.status === "cancelled" ? "保留选择 " : current?.confirmed ? "本批所选 " : "将导入 ") + selectedCount() + " 件" +
      (imported ? " · " + imported + " 件已在资料库" + (canSelect() ? "，会跳过" : "") : "");
    const outside = current?.selection_counts?.outside_filter || 0;
    $("outside-filter").textContent = `其中 ${outside} 件不在当前筛选结果中`;
    $("outside-filter").hidden = !canSelect() || !outside || !filtersAreCurrent();
    $("save-hint").textContent = saveError ? "选择尚未保存，请重试后再导入。"
      : saving || pending.size ? "正在保存选择…" : current && canSelect() ? "选择已保存" : "";
    $("save-retry").hidden = !saveError;
  }
  function controls() {
    view.querySelectorAll("button[data-action]").forEach((button) => { button.disabled = busy; });
    ["history", "limit"].forEach((id) => { $(id).disabled = busy; });
    const searchable = Boolean(current && !current.directory_only && current.summary?.discovered);
    ["search", "query", "filter", "only-new", "only-unimported"].forEach((id) => {
      $(id).disabled = busy || !searchable;
    });
    $("search-hint").hidden = searchable;
    $("search-hint").textContent = !current || current.directory_only ? "请选择已有导入记录，再搜索标题或作者。"
      : ongoing.has(current.status) ? "正在读取作品，读取后即可搜索。"
      : "当前清单暂无作品可搜索；需要新批次时，请让 Agent 发起导入。";
    const currentScope = filtersAreCurrent();
    $("confirm").disabled = busy || !canSelect() || !currentScope || !selectedCount() || pending.size > 0 ||
      Boolean(saving) || saveError || (!current.complete && !$("partial").checked);
    $("confirm").hidden = Boolean(current?.day || current?.confirmed || current?.directory_only || current?.status === "cancelled");
    if (jobId) $("history").value = jobId;
    $("bulk").hidden = !canSelect();
    ["select-all", "exclude-all", "select-page", "select-filtered", "exclude-filtered", "select-folder", "exclude-folder"].forEach((id) => {
      $(id).disabled = busy || !canSelect() || !currentScope;
    });
    const pageChoices = [...$("items").querySelectorAll('input[data-eligible="true"]')];
    const pageSelected = pageChoices.filter((input) => input.checked).length;
    $("select-page").checked = pageChoices.length > 0 && pageSelected === pageChoices.length;
    $("select-page").indeterminate = pageSelected > 0 && pageSelected < pageChoices.length;
    $("select-page").disabled ||= !pageChoices.length;
    const counts = currentScope ? current?.selection_counts : null;
    $("select-filtered").textContent = counts ? `选择筛选结果（${counts.filtered} 件）` : "选择筛选结果";
    $("select-all").textContent = counts ? `选择整份清单（${counts.all} 件）` : "选择整份清单";
    $("select-filtered").disabled ||= !counts?.filtered;
    $("select-all").disabled ||= !counts?.all;
    $("exclude-filtered").disabled ||= !current?.total;
    $("exclude-all").disabled ||= !selectedCount();
    ["select-folder", "exclude-folder"].forEach((id) => { $(id).hidden = !$("filter").value || !searchable; });
    $("previous").disabled = busy || !current || page <= 1;
    $("next").disabled = busy || !current?.has_more;
    $("retry").hidden = !current?.can_retry;
    $("retry").disabled = busy || !current?.can_retry;
    $("stop").hidden = !current || current.directory_only && !ongoing.has(current.status) ||
      !(ongoing.has(current.status) || canSelect());
    $("stop").disabled = busy || !isDisplayed(jobId) || Boolean(current?.cancel_requested);
    $("stop").textContent = current?.cancel_requested ? "正在停止…"
      : current?.confirmed ? "取消剩余任务" : canSelect() ? "取消本批" : "停止读取";
    $("delete-history").disabled = busy || !isDisplayed(jobId);
    $("reload-batch").hidden = !jobId || Boolean(current) || busy;
    view.querySelectorAll("input[data-work]").forEach((input) => {
      input.disabled = busy || !canSelect() || !currentScope || input.dataset.eligible !== "true";
    });
    selectionStatus();
    syncRecordMode();
  }
  function syncRecordMode() {
    const hasHistory = [...$("history").options].some((option) => option.value);
    view.classList.toggle("is-idle", !current);
    view.classList.toggle("no-records", !hasHistory);
  }
  function run(action, options) {
    if (busy) return activeRun;
    activeRun = perform(action, options);
    return activeRun;
  }
  async function perform(action, {flush = true} = {}) {
    const route = routeVersion;
    busy = true; stopPolling(); generation++; clearTimeout(searchTimer);
    $("error").textContent = ""; controls();
    try {
      if (flush) await flushSelections();
      if (route === routeVersion && active()) await action();
    } catch (error) {
      if (route !== routeVersion) return;
      if (jobId && !current) {
        $("status").textContent = "无法读取批次 " + jobId.slice(-8);
        $("summary").textContent = "请重新加载批次或从历史任务选择其他记录。";
      }
      const detail = String(error?.message || "操作未完成");
      const message = "抖音收藏操作失败：" + detail;
      $("error").textContent = message; D.toast(message);
    } finally {
      busy = false; controls(); schedule();
    }
  }
  function schedule() {
    stopPolling();
    if (active() && jobId && ongoing.has(current?.status)) {
      pollTimer = setTimeout(() => run(load), 2500);
    }
  }
  function queueChoices(ids, selected) {
    if (busy || !canSelect()) return;
    const items = new Map((current.items || []).map((item) => [item.work_id, item]));
    for (const id of ids) {
      const input = [...$("items").querySelectorAll("input[data-work]")].find((box) => box.dataset.work === id);
      if (!input || input.disabled) continue;
      const previous = pending.get(id)?.previous ?? Boolean(items.get(id)?.selected);
      pending.set(id, {selected, previous});
      input.checked = selected;
    }
    saveError = false; clearTimeout(saveTimer);
    saveTimer = setTimeout(() => flushSelections().catch(() => {}), 400);
    controls();
  }
  async function flushSelections() {
    clearTimeout(saveTimer);
    if (saving) {
      await saving;
      if (pending.size) return flushSelections();
      return;
    }
    if (!pending.size) return;
    const batch = new Map(pending), target = jobId;
    const task = (async () => {
      const changes = [...batch].map(([work_id, change]) => ({
        work_id, selected: change.selected,
      }));
      if (changes.length) {
        await request(base + "/" + encodeURIComponent(target) + "/selection", {changes});
      }
      await load();
      for (const [id, change] of batch) if (pending.get(id) === change) pending.delete(id);
      saveError = false;
    })();
    saving = task; controls();
    try { await task; }
    catch (error) {
      if (error.status === 409 && target === jobId) {
        try { await load(); } catch (_error) { /* Keep unsaved choices if the state cannot be read. */ }
        if (!canSelect()) {
          pending.clear(); saveError = false;
          if (current) render(current);
          D.toast("本批状态已改变，未保存的勾选不能继续提交。可以选择其他记录，需要新批次时请交给 Agent。");
          return;
        }
      }
      saveError = true; D.toast("选择尚未保存：" + error.message); throw error;
    } finally { saving = null; controls(); }
    if (pending.size) return flushSelections();
  }
  function clearFilters() {
    loadedFilters = null;
    $("selection-options").open = false;
    page = 1; $("query").value = ""; $("filter").value = "";
    $("only-new").checked = false; $("only-unimported").checked = true;
    $("partial").checked = false;
  }
  function resetView(message = "请选择已有导入记录") {
    current = null; pending.clear(); saveError = false;
    clearTimeout(saveTimer); clearTimeout(elapsedTimer); clearFilters();
    $("status").textContent = message;
    $("batch-updated").textContent = "";
    $("summary").textContent = "选择已有清单中的作品，确认后继续下载和分析。";
    ["waits", "warnings", "items", "error"].forEach((id) => $(id).replaceChildren());
    ["auth", "gateway", "partial-row", "cancelled", "progress", "elapsed", "library", "selection-inheritance"].forEach((id) => { $(id).hidden = true; });
    $("filter").replaceChildren(node("option", "全部收藏夹")); $("filter").firstChild.value = "";
    $("filter").hidden = true; $("page").textContent = "第 1 / 1 页 · 匹配 0 件";
    controls();
  }
  function formatTime(value) {
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? "" : new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
    }).format(date);
  }
  async function history() {
    const rows = await request(base);
    $("history").replaceChildren(node("option", "选择已有任务")); $("history").firstChild.value = "";
    for (const item of rows) {
      const scope = item.day ? item.day + (item.source === "backfill" ? " 补录" : " 收藏") :
        item.directory_only ? "仅目录" : item.folder_ids?.length ? item.folder_ids.length + " 个收藏夹" : "全部收藏";
      const count = item.directory_only ? (item.folders?.length || 0) + " 个夹" : (item.summary?.discovered || 0) + " 件";
      const option = node("option", [formatTime(item.created_at), item.nickname, scope, count,
        item.status_label || item.status, legacy(item) ? "旧版本" : ""].filter(Boolean).join(" · "));
      option.value = item.job_id; $("history").append(option);
    }
    $("history").value = jobId || "";
    syncRecordMode();
  }
  function elapsed() {
    if (!current?.created_at) { $("elapsed").hidden = true; return; }
    const end = ongoing.has(current.status) ? Date.now() : Date.parse(current.updated_at || current.created_at);
    const seconds = Math.max(0, Math.floor((end - Date.parse(current.created_at)) / 1000));
    if (!Number.isFinite(seconds)) return;
    $("elapsed").hidden = false;
    $("elapsed").textContent = (ongoing.has(current.status) ? "本批已用时 " : "本批用时 ") +
      Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0");
  }
  function render(data) {
    current = data; updateJobAddress();
    const summary = data.summary || {}, reading = ongoing.has(data.status) && !data.confirmed;
    const directoryReady = data.directory_only && ["completed", "completed_with_warnings"].includes(data.status);
    const label = directoryReady ? legacy(data) ? "旧版本目录记录" : "收藏夹目录已读取" : data.status_label || data.status;
    $("status").textContent = "当前批次 · " + (data.nickname || "收藏任务") + " · " + label;
    $("inventory-hint").textContent = canSelect() ? "勾选后确认导入。"
      : data.status === "cancelled" ? "本批已取消，清单仅供查看。"
      : data.confirmed || data.day ? "清单仅供查看。已入库的作品可打开资料。" : "读取完成后更新清单。";
    $("batch-updated").textContent = [data.day || formatTime(data.created_at), "批次 " + jobId.slice(-8),
      data.updated_at && "更新于 " + formatTime(data.updated_at)].filter(Boolean).join(" · ");
    $("status").classList.toggle("is-running", ongoing.has(data.status));
    const discovered = summary.discovered || 0, imported = summary.in_library ?? summary.imported ?? 0;
    $("summary").textContent = directoryReady ? "已读取 " + (data.folders?.length || 0) + " 个收藏夹 · 尚未读取作品"
      : reading ? (data.cancel_requested ? "正在停止读取" : data.directory_only ? "正在读取收藏夹目录" : "正在读取作品") + " · 已读 " + discovered + " 件"
      : data.confirmed ? "所选 " + (summary.selected || 0) + " 件 · 已完成 " + (summary.completed || 0) + " · 失败 " + (summary.failed || 0) + " · 处理中 " + (summary.active || 0)
      : "共 " + discovered + " 件：未入库 " + Math.max(0, discovered - imported) + "、已在资料库 " + imported +
        (data.first_read ? " · 首次读取" : " · 新增 " + (summary.new || 0));
    const waits = {needs_auth: "需要登录", awaiting_agent_analysis: "待外部 Agent 接续", waiting_confirmation: "待本人确认", needs_review: "待复核"};
    $("waits").textContent = Object.entries(waits).filter(([status]) => summary.child_status_counts?.[status])
      .map(([status, text]) => text + " " + summary.child_status_counts[status]).join(" · ");
    $("warnings").replaceChildren(...(data.warnings || []).map((text) => node("li", text)));
    if (legacy(data)) {
      $("warnings").prepend(node("li", "此目录的分页未完成。需要完整清单时，请让 Agent 发起新的收藏读取。"));
    }
    const inheritance = data.selection_inheritance || {}, hints = [];
    if (inheritance.selected) hints.push("沿用了上次的 " + inheritance.selected + " 件选择，已入库作品仍会跳过。");
    if (inheritance.ignored_legacy) hints.push("旧批次中 " + inheritance.ignored_legacy + " 件勾选的来源无法确认，本次未沿用。需要导入的作品请重新勾选。");
    $("selection-inheritance").textContent = hints.join(" ");
    $("selection-inheritance").hidden = !hints.length;
    $("auth").hidden = !(data.status === "needs_auth" || summary.child_status_counts?.needs_auth);
    $("gateway").hidden = !(data.analysis_mode === "gateway" && data.confirmed && ongoing.has(data.status));
    $("partial-row").hidden = data.complete || data.directory_only || data.confirmed || data.status !== "needs_selection";
    $("retry").textContent = data.confirmed ? "重试失败作品" : data.status === "needs_auth" ? "授权好了，重试读取" : "重试读取";
    $("cancelled").hidden = data.status !== "cancelled";
    const cancellationOnly = data.status === "cancelled" && ["已取消", "任务已取消"].includes(String(data.error_message || "").trim());
    $("error").textContent = cancellationOnly ? "" : data.error_message || "";
    const entryIds = data.imported_entry_ids || [];
    $("library").hidden = !entryIds.length;
    $("library").href = "/?favorites_job=" + encodeURIComponent(jobId);
    $("library").textContent = "在资料库查看本批（" + entryIds.length + " 件）";
    $("progress").hidden = !ongoing.has(data.status) && !data.confirmed;
    $("progress").classList.toggle("is-indeterminate", reading);
    if (reading) $("progress").removeAttribute("aria-valuenow");
    else $("progress").setAttribute("aria-valuenow", String(Math.round((data.progress || 0) * 100)));
    $("progress").setAttribute("aria-valuemin", "0"); $("progress").setAttribute("aria-valuemax", "100");
    $("progress-fill").style.width = Math.min(100, Math.max(0, (data.progress || 0) * 100)) + "%";
    clearTimeout(elapsedTimer); elapsed();
    if (ongoing.has(data.status) && active()) elapsedTimer = setTimeout(function tick() {
      if (!active() || !ongoing.has(current?.status)) return;
      elapsed(); elapsedTimer = setTimeout(tick, 1000);
    }, 1000);
    const filter = $("filter").value;
    $("filter").replaceChildren(node("option", "全部收藏夹")); $("filter").firstChild.value = "";
    for (const folder of data.folders || []) {
      const option = node("option", folder.name); option.value = folder.id; $("filter").append(option);
    }
    $("filter").value = filter; $("filter").hidden = !data.folders?.length;
    const focused = document.activeElement?.dataset?.work;
    $("items").replaceChildren();
    for (const item of data.items || []) {
      const row = node("div", null, "favorites-item row--check"), input = node("input");
      input.type = "checkbox"; input.dataset.work = item.work_id;
      const change = pending.get(item.work_id);
      if (change) change.previous = Boolean(item.selected);
      input.checked = change ? change.selected : item.selected;
      input.dataset.eligible = String(!item.entry_id && !["unsupported", "unavailable"].includes(item.disposition) &&
        item.source_kind !== "article" && (item.source_kind !== "image_note" || data.include_images));
      row.dataset.eligible = input.dataset.eligible;
      input.setAttribute("aria-label", "选择 " + item.title);
      input.addEventListener("change", () => queueChoices(input.selectionWorkIds || [item.work_id], input.checked));
      const content = node("div", null, "favorites-item-content");
      const match = item.title.match(/(\s*#[^\s#]+){2,}\s*$/);
      const display = match ? item.title.slice(0, match.index).trim() || item.title : item.title;
      let title = node("span", display, "favorites-item-title");
      try {
        const url = new URL(item.canonical_url);
        if (url.protocol === "https:" && url.hostname === "www.douyin.com") {
          title = node("a", display, "favorites-item-title"); title.href = url.href;
          title.target = "_blank"; title.rel = "noopener noreferrer";
        }
      } catch (_error) { /* Invalid source links remain plain text. */ }
      title.title = item.title; content.append(title);
      if (match && display !== item.title) content.append(node("small", match[0].trim(), "favorites-item-topics"));
      content.append(node("small", (item.author || "未知作者") + " · " + (item.source_kind_label || (item.source_kind === "video" ? "视频" : item.source_kind === "image_note" ? "图文" : "文章")) + (item.is_new && !data.first_read ? " · 新发现" : "")));
      if (item.error_message) content.append(node("small", item.error_message, "dialog-error"));
      const cancelledPending = data.status === "cancelled" && ["pending", "excluded"].includes(item.disposition);
      const status = item.entry_id ? "已在资料库" : cancelledPending ? "未导入（已取消）" : item.disposition === "excluded" ? input.checked ? "待导入" : "未选择" : item.disposition_label || ({pending: "待导入", unsupported: "暂不支持", unavailable: "不可用", active: "处理中", completed: "已完成", failed: "失败"}[item.disposition] || item.disposition);
      const badge = node("span", status, "favorites-item-state"); badge.dataset.state = item.entry_id ? "imported" : item.disposition;
      const meta = node("div", null, "favorites-item-side"); meta.append(badge);
      if (item.entry_id) {
        const link = node("a", "打开资料"); link.href = "/articles/" + encodeURIComponent(item.entry_id);
        meta.append(link);
      }
      row.append(input, content, meta); $("items").append(row);
      if (focused === item.work_id) input.focus({preventScroll: true});
    }
    if (!data.items?.length) $("items").append(node("p", data.directory_only ? "目录已读取。请让 Agent 根据目录选择收藏夹并发起作品读取。" : "当前筛选下暂无作品。"));
    page = data.page || page;
    const totalPages = Math.max(1, Math.ceil((data.total || 0) / Number($("limit").value)));
    $("page").textContent = "第 " + page + " / " + totalPages + " 页 · 匹配 " + (data.total || 0) + " 件";
    controls();
  }
  function filters() {
    return {query: $("query").value, folder_id: $("filter").value || null,
      only_new: $("only-new").checked, only_unimported: $("only-unimported").checked};
  }
  function filtersAreCurrent() { return loadedFilters === JSON.stringify(filters()); }
  async function load({switching = false} = {}) {
    if (!jobId) return;
    const token = generation, target = jobId;
    const values = filters(), params = new URLSearchParams({page, limit: $("limit").value, query: values.query});
    if (values.folder_id) params.set("folder_id", values.folder_id);
    if (values.only_new) params.set("only_new", "true");
    if (values.only_unimported) params.set("only_unimported", "true");
    const data = await request(base + "/" + encodeURIComponent(target) + "?" + params);
    if (token === generation && target === jobId && active()
        && (switching || new URLSearchParams(location.search).get("job") === target)) {
      if (data.job_id !== target) throw new Error("返回的批次不匹配，请重新加载");
      loadedFilters = JSON.stringify(values);
      render(data);
    }
  }
  async function confirmImport() {
    if (!canSelect()) throw new Error("本批已不能导入，请选择其他记录，需要新批次时请交给 Agent");
    const target = jobId;
    const count = selectedCount(), preview = current.confirmation_preview || {};
    if (!count) throw new Error("请先选择尚未入库的作品");
    const mode = "外部 Agent，后续由外部 Agent 接续";
    const outside = current.selection_counts?.outside_filter || 0;
    $("confirm-description").textContent = "将处理 " + count + " 件所选作品" +
      (preview.new_tasks != null ? "：新建 " + preview.new_tasks + " 个任务，复用 " + (preview.reused_tasks || 0) + " 个进行中任务" : "") +
      (outside ? `。其中 ${outside} 件不在当前筛选结果中` : "") +
      "。清单中 " + (preview.already_imported ?? current.summary?.in_library ?? current.summary?.imported ?? 0) +
      " 件已在资料库，会跳过。后续会下载、识别并分析作品。分析方式：" + mode + "。预计下载量和总用时暂无法估算。";
    const dialog = $("confirm-dialog"), form = $("confirm-form"), input = $("confirm-count"), button = $("confirm-submit");
    $("confirm-count-label").hidden = count <= 30; input.value = "";
    const update = () => {
      button.disabled = count > 30 && input.value.trim() !== String(count);
      input.setCustomValidity(""); input.removeAttribute("aria-invalid");
    };
    update();
    const ok = await new Promise((resolve) => {
      let settled = false;
      const finish = (value) => {
        if (settled) return; settled = true;
        form.removeEventListener("submit", submit); dialog.removeEventListener("cancel", cancel);
        dialog.removeEventListener("close", close); input.removeEventListener("input", update);
        input.removeEventListener("keydown", enter);
        dialog.close(); resolve(value);
      };
      const submit = (event) => {
        event.preventDefault();
        if (event.submitter?.value === "confirm") { if (!button.disabled) finish(true); }
        else finish(false);
      };
      const cancel = (event) => { event.preventDefault(); finish(false); };
      const close = () => finish(false);
      const enter = (event) => {
        if (event.key !== "Enter" || !D.canUsePageKeys(event) || event.repeat) return;
        event.preventDefault(); update();
        if (button.disabled) {
          input.setCustomValidity("请输入本次选择的 " + count + " 件。");
          input.setAttribute("aria-invalid", "true"); input.reportValidity();
        } else form.requestSubmit(button);
      };
      form.addEventListener("submit", submit); dialog.addEventListener("cancel", cancel);
      dialog.addEventListener("close", close); input.addEventListener("input", update);
      input.addEventListener("keydown", enter);
      dialog.showModal(); (count > 30 ? input : button).focus();
    });
    if (!ok || !isDisplayed(target)) return;
    await request(base + "/" + encodeURIComponent(target) + "/confirm", {accept_partial: $("partial").checked});
    await load(); await history();
    if (isDisplayed(target)) D.navigate("/jobs/" + encodeURIComponent(target));
  }
  let dailyRequest = 0;
  async function readDaily() {
    const serial = ++dailyRequest, day = $("daily-day").value;
    const status = $("daily-status"), items = $("daily-items");
    const phases = {unread:"尚未清点", reading:"清点中", provisional:"暂定", waiting:"等待复查",
      continue:"分轮读取中", retry:"待补查", review:"待核查", auth:"需要登录",
      blocked:"日期未验证", complete:"已清点", cancelled:"已取消"};
    const labels = {existing:"库中已有", completed:"已入库", awaiting_agent_analysis:"待 AI 处理",
      needs_auth:"需要登录", needs_review:"待复核", failed:"处理失败", cancelled:"已取消",
      trashed:"仍在废纸篓", conflict:"处理选项冲突", missing:"资料不可用"};
    const local = (value) => value.slice(0,16).replace("T"," ");
    status.textContent = "正在读取本地记录…";
    items.replaceChildren();
    try {
      const data = await request("/api/favorites/daily-sync" + (day ? "?day=" + encodeURIComponent(day) : ""));
      if (serial !== dailyRequest) return;
      if (data.day) $("daily-day").value = data.day;
      $("daily-subscription").textContent = !data.time_verified ? "收藏日期未验证，按日导入已关闭" :
        data.auth_paused ? "每日导入已暂停，请恢复原账号授权" :
        data.enabled ? "每天 " + data.daily_time + " 检查 · " + data.timezone : "每日导入已停用";
      status.replaceChildren();
      if (!data.windows.length) status.append(node("p","尚未清点"));
      for (const w of data.windows) {
        const next = w.next_check_at || w.next_retry_at;
        const note = [phases[w.inventory_state] || "待核查", local(w.start) + " 至 " + local(w.end)];
        if (w.as_of) note.push("截至 " + local(w.as_of));
        else if (w.provisional) note.push("暂定 " + w.provisional + " 件");
        if (w.skipped) note.push("跳过图文或不可用作品 " + w.skipped + " 件");
        if (next) note.push("下次检查 " + local(next));
        const line = node("p", note.join(" · "));
        if (w.job_id) {
          const link = node("a", "查看任务", "text-button");
          link.href = "/jobs/" + encodeURIComponent(w.job_id); line.append("  ",link);
        }
        status.append(line);
      }
      for (const warning of data.warnings) status.append(node("p", warning, "hint-copy"));
      if (data.items.length) {
        status.append(node("p", "已核实 " + data.summary.total + " 条视频，已入库 " +
          data.summary.in_library + " 条。收藏时间按抖音列表推算。"));
      } else if (data.inventory_complete) status.append(node("p","截至本次清点无新增视频"));
      for (const item of data.items) {
        const row = node("div", null, "favorites-daily-row");
        const title = node("a", item.title);
        title.href = item.original_url; title.target = "_blank"; title.rel = "noopener noreferrer";
        title.title = item.title + " · " + item.author + " · 发布于 " + local(item.published_at);
        row.append(title, node("span", item.times.map(local).join("、")));
        const label = labels[item.status] || "处理中";
        const href = item.entry_id ? "/articles/" + encodeURIComponent(item.entry_id) :
          item.job_id ? "/jobs/" + encodeURIComponent(item.job_id) : null;
        const link = node(href ? "a" : "span", label);
        if (href) link.href = href;
        if (item.entry_id) link.textContent = label + " · 打开资料";
        row.append(link); items.append(row);
      }
    } catch (error) {
      if (serial === dailyRequest) status.textContent = error.message || "无法读取收藏进度";
    }
  }
  function refreshProgress() {
    readDaily();
    if (current && !canSelect()) run(load);
  }
  $("daily").addEventListener("toggle", () => { if ($("daily").open) refreshProgress(); });
  $("daily-day").addEventListener("change", readDaily);
  $("daily-refresh").addEventListener("click", refreshProgress);
  function search() { return run(async () => { page = 1; await load(); }); }
  function scheduleSearch() {
    controls();
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => { if (busy) scheduleSearch(); else search(); }, 300);
  }
  window.addEventListener("douku:route", async (event) => {
    const route = ++routeVersion;
    const path = String(event.detail.path || "").split("?")[0];
    if (path !== "/imports/favorites") {
      dailyRequest++;
      $("selection-options").open = false;
      stopPolling(); clearTimeout(elapsedTimer); clearTimeout(searchTimer); generation++; return;
    }
    D.hideAllViews(); D.setPage("imports-favorites"); D.setNav("imports-nav"); view.classList.remove("hidden");
    document.title = "导入抖音收藏 · Dou-wiki"; D.warnIfWorkerDown("imports-favorites-view");
    const requested = new URLSearchParams(location.search).get("job");
    // Do not discard pending selections or let an old response repaint a different route.
    generation++;
    if (requested !== jobId) {
      $("items").replaceChildren();
      current = null;
      controls();
    }
    if (busy) await activeRun;
    if (route !== routeVersion) return;
    await run(async () => {
      if (requested !== jobId) { jobId = requested; resetView(jobId ? "正在读取批次…" : undefined); }
      await history(); if (jobId) await load();
    });
    if (route !== routeVersion || !active()) return;
    if ($("daily").open) readDaily();
    request("/api/auth/status").then((data) => {
      const channel = data.channels?.douyin;
      if (!channel || !active() || route !== routeVersion) return;
      const link = node("a", "检查抖音账号授权"); link.href = "/settings/auth?channel=douyin";
      const authLabel = channel.user_state_label || "授权状态需在设置页检查";
      $("auth-state").replaceChildren(node("span", authLabel + " · "), link);
      $("auth-state").title = `${authLabel} · 检查抖音账号授权`;
    }).catch(() => {});
  });
  $("history").addEventListener("change", () => {
    const next = $("history").value;
    if (busy || next === jobId) return;
    const route = routeVersion;
    run(async () => {
      jobId = next || null;
      resetView(jobId ? "正在读取批次…" : undefined);
      if (jobId) {
        try { await load({switching: true}); }
        catch (error) {
          if (routeVersion === route && jobId === next && active()) updateJobAddress();
          throw error;
        }
      } else updateJobAddress();
    });
  });
  for (const id of ["reload-batch", "refresh"]) {
    $(id).addEventListener("click", () => run(async () => { await history(); await load(); }));
  }
  $("search").addEventListener("click", search);
  ["filter", "only-new", "only-unimported", "limit"].forEach((id) => $(id).addEventListener("change", search));
  $("query").addEventListener("input", scheduleSearch);
  $("query").addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || !D.canUsePageKeys(event) || event.repeat) return;
    event.preventDefault(); search();
  });
  $("previous").addEventListener("click", () => run(async () => { page--; await load(); }));
  $("next").addEventListener("click", () => run(async () => { page++; await load(); }));
  $("select-page").addEventListener("change", (event) => queueChoices(
    [...$("items").querySelectorAll('input[data-eligible="true"]')].map((box) => box.dataset.work), event.target.checked));
  const selectionOptions = $("selection-options");
  const closeSelectionOptions = () => {
    selectionOptions.open = false;
    selectionOptions.querySelector("summary").focus();
  };
  selectionOptions.addEventListener("click", (event) => {
    if (event.target.closest("button")) closeSelectionOptions();
  });
  selectionOptions.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && selectionOptions.open && D.canUsePageKeys(event) && !event.repeat) {
      event.preventDefault(); event.stopPropagation(); closeSelectionOptions();
    }
  });
  const closeOutsideSelectionOptions = (event) => {
    if (selectionOptions.open && !selectionOptions.contains(event.target)) selectionOptions.open = false;
  };
  document.addEventListener("pointerdown", closeOutsideSelectionOptions);
  document.addEventListener("focusin", closeOutsideSelectionOptions);
  [true, false].forEach((selected) => {
    $(selected ? "select-filtered" : "exclude-filtered").addEventListener("click", () => run(async () => {
      await request(base + "/" + encodeURIComponent(jobId) + "/selection", {selected, filters: filters()}); await load();
    }));
    $(selected ? "select-folder" : "exclude-folder").addEventListener("click", () => run(async () => {
      await request(base + "/" + encodeURIComponent(jobId) + "/selection", {selected, filters: {
        folder_id: $("filter").value, only_unimported: true,
      }}); await load();
    }));
  });
  [true, false].forEach((selected) => $(selected ? "select-all" : "exclude-all").addEventListener("click", () => run(async () => {
    const scope = selected ? {filters: {only_unimported: true}} : {};
    await request(base + "/" + encodeURIComponent(jobId) + "/selection", {selected, ...scope}); await load();
  })));
  $("save-retry").addEventListener("click", () => run(async () => { await flushSelections(); }, {flush: false}));
  $("partial").addEventListener("change", controls);
  $("confirm").addEventListener("click", () => run(confirmImport));
  $("retry").addEventListener("click", () => run(async () => {
    await request(base + "/" + encodeURIComponent(jobId) + "/retry", {}); await load();
  }));
  $("stop").addEventListener("click", () => run(async () => {
    const target = jobId;
    if (!isDisplayed(target)) return;
    const ok = await D.confirmDanger({title: current.confirmed ? "取消剩余任务" : canSelect() ? "取消本批" : "停止本批读取",
      confirmLabel: "确认停止", description: batchLabel() + "。保留已读清单、选择和已入库资料。其他批次也在使用的任务会继续。需要新批次时，请让 Agent 发起导入。"});
    if (ok && isDisplayed(target)) { await request("/api/jobs/" + encodeURIComponent(target) + "/cancel", {}); await load(); await history(); }
  }));
  $("clear-cache").addEventListener("click", () => run(async () => {
    const route = routeVersion;
    const preview = await request("/api/favorites/cache/clear", {confirmed: false});
    if (route !== routeVersion || !active()) return;
    const ids = preview.run_ids || [];
    const kept = preview.preserved_selections || [];
    const summary = ids.slice(0, 6).map((id) => "#" + id.slice(-8)).join("、");
    const note = kept.length ? "保留 " + kept.length + " 个已保存选择的批次，共勾选 " +
      kept.reduce((n, row) => n + row.selected, 0) + " 件。" : "";
    if (!await D.confirmDanger({title: "清理收藏缓存", confirmLabel: "确认清理",
      description: preview.will_delete.join("、") + "，共 " + preview.run_count + " 份。" +
        (summary ? "将移除批次 " + summary + (ids.length > 6 ? " 等。" : "。") : "") + note +
        "保留" + preview.will_keep.join("、") + "。"})) return;
    if (route !== routeVersion || !active()) return;
    const result = await request("/api/favorites/cache/clear", {confirmed: true, run_ids: preview.run_ids});
    if (result.run_ids?.includes(jobId)) {
      jobId = null;
      if (route === routeVersion) updateJobAddress();
      resetView("本批缓存已清除，请选择其他导入记录");
    }
    await history();
    D.toast("已清除 " + result.run_count + " 份本地收藏缓存");
  }));
  $("delete-history").addEventListener("click", () => run(async () => {
    const target = jobId;
    if (!isDisplayed(target)) throw new Error("请先选择一条导入记录");
    const path = "/api/imports/" + encodeURIComponent(jobId);
    const preview = await D.api(path, {method: "DELETE", body: JSON.stringify({confirmed: false})});
    if (!isDisplayed(target)) return;
    if (!await D.confirmDanger({title: "删除这条导入记录", confirmLabel: "确认删除",
      description: batchLabel() + "。" + preview.will_delete.join("；") + "。保留：" + preview.will_keep.join("；")})) return;
    if (!isDisplayed(target)) return;
    await D.api(path, {method: "DELETE", body: JSON.stringify({confirmed: true})});
    const stillHere = isDisplayed(target);
    jobId = null;
    if (stillHere) updateJobAddress();
    resetView("已删除该导入记录，已入库资料仍保留。");
    await history();
  }));
  $("library").addEventListener("click", (event) => { event.preventDefault(); D.navigate($("library").getAttribute("href")); });
  controls();
})();
