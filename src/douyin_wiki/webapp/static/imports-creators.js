(() => {
  "use strict";
  const D = window.Douku;
  if (!D) return;
  let jobId = null;
  let page = 1;
  let current = null;
  let timer = null;
  let generation = 0;
  let selectionBusy = false;
  let requestId = 0, searchTimer = null;
  const pageSize = 50;
  D.bindCheckList(D.$("creator-items"));
  const settle = new Set([
    "needs_selection", "failed", "completed", "completed_with_warnings",
    "needs_auth", "needs_review", "waiting_confirmation", "cancelled",
  ]);

  function stopPolling() {
    clearTimeout(timer);
    timer = null;
  }

  function viewActive() {
    return !D.$("imports-creators-view").classList.contains("hidden");
  }

  function statusOf(data = current) {
    return data?.job?.status || data?.status || "";
  }

  function schedule() {
    stopPolling();
    const status = statusOf();
    if (!viewActive() || !jobId || (status && settle.has(status))) return;
    timer = setTimeout(() => loadInventory(), 2500);
  }

  function beijingStamp(value) {
    if (!value) return "尚未同步";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    const text = new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    }).format(date);
    return `${text}（北京时间）`;
  }

  function clockFromSeconds(seconds) {
    const total = Number(seconds);
    if (!Number.isFinite(total) || total <= 0) return "";
    const rounded = Math.round(total);
    const minutes = Math.floor(rounded / 60);
    const secs = rounded % 60;
    return `${minutes}:${String(secs).padStart(2, "0")}`;
  }

  function kindLabel(work) {
    return work.source_kind_label
      || {video: "视频", image_note: "图文", article: "文章"}[work.source_kind]
      || "作品";
  }

  function decisionText(work) {
    if (work.entry_id) return "已入库";
    if (work.decision === "skipped") return "已跳过";
    if (work.decision === "selected") return "已勾选";
    return statusOf() === "needs_selection" ? "待决定" : "尚未入库";
  }

  function applyFocusMode() {
    const focused = Boolean(jobId);
    D.$("imports-creators-view")?.classList.toggle("is-idle", !focused);
    D.$("creators-list")?.classList.toggle("hidden", focused);
    const bar = D.$("creator-focus-bar");
    if (bar) bar.classList.toggle("hidden", !focused);
    if (!focused) return;
    const job = current?.job;
    const name = job?.display_title || job?.result?.creator_name || "这位博主";
    D.$("creator-focus-name").textContent = name;
    const status = statusOf();
    const reading = ["queued", "resolving", "inventorying"].includes(status);
    D.$("creator-focus-copy").textContent = !status ? "正在读取批次…"
      : status === "needs_selection" ? "选择要导入的作品，跳过其余作品后再确认。"
      : reading ? "清点完成后可以选择作品。进度会自动刷新。"
      : settle.has(status) ? "清单仅供查看，可返回任务查看结果。"
      : "进度会自动刷新。请返回任务查看每件作品的处理情况。";
    const back = D.$("creator-back-job");
    if (back) {
      back.href = `/jobs/${encodeURIComponent(jobId)}`;
      back.onclick = (event) => {
        event.preventDefault();
        D.navigate(`/jobs/${encodeURIComponent(jobId)}`);
      };
    }
  }

  async function loadCreators() {
    const data = await D.api("/api/creators");
    const root = D.$("creators-list");
    if (!data.items?.length) {
      root.replaceChildren(D.emptyState("还没有已同步的博主", "请让 Agent 导入博主作品。"));
      return;
    }
    const heading = D.node("div", null, "creator-records-heading");
    ["博主", "作品数", "上次同步"].forEach((label) => heading.append(D.node("span", label)));
    root.replaceChildren(heading, ...data.items.map((creator) => {
      const card = D.node("article", null, "creator-row");
      const name = D.node("h2", creator.nickname); name.title = creator.nickname;
      const updated = D.node("time", beijingStamp(creator.last_synced_at));
      updated.title = `上次同步 ${beijingStamp(creator.last_synced_at)}`;
      if (creator.last_synced_at) updated.dateTime = creator.last_synced_at;
      card.append(
        name,
        D.node("p", `${creator.work_count || 0} 个作品`),
        updated,
      );
      return card;
    }));
  }

  function renderInventory() {
    const root = D.$("creator-items");
    root.replaceChildren();
    const status = statusOf();
    const choosing = status === "needs_selection";
    D.$("creator-status").textContent = current.job
      ? [...new Set([current.job.state_label, current.job.message_for_user].filter(Boolean))].join(" · ")
      : (status || "尚未开始清点");
    D.$("creator-inventory-hint").textContent = choosing
      ? "全选和批量跳过会应用到全部页。已入库作品不会重复处理。" : "本批清单仅供查看。";
    const summary = current.summary || {};
    const notImported = Number(summary.not_imported ?? 0);
    const selectedCount = Number(summary.selected || 0);
    const imported = Number(summary.imported || 0);
    const pageItems = current.items || [];
    const fresh = pageItems.filter((item) => item.is_new === true || item.is_new_label === "新增作品").length;
    const filter = D.$("creator-not-imported");
    filter.disabled = false;
    D.$("creator-query").disabled = false;
    D.$("creator-partial").disabled = false;
    const counts = `尚未入库 ${notImported} · 已勾选 ${selectedCount} · 已入库 ${imported}`;
    const children = current.job?.result?.child_status_counts;
    const progress = children && !choosing ? [
      "已完成 " + ((children.completed || 0) + (children.completed_with_warnings || 0)),
      "失败 " + (children.failed || 0),
      "待 Agent 接续 " + (children.awaiting_agent_analysis || 0),
      children.cancelled ? "已取消 " + children.cancelled : "",
    ].filter(Boolean).join(" · ") : "";
    D.$("creator-summary").textContent = [
      current.partial && choosing ? "清单可能不完整，确认前需要额外勾选。" : (progress || counts) + "。",
      `本页 ${pageItems.length} 条，其中新作品 ${fresh} 条。`,
      filter?.checked && imported ? "取消「只看尚未入库」可查看全部。" : "",
    ].filter(Boolean).join(" ");
    D.$("creator-partial-row").hidden = !current.partial || status !== "needs_selection";
    const pendingCount = Number(summary.pending || 0);
    D.$("creator-selected-count").textContent = "已选 " + selectedCount + " · 已跳过 " +
      Number(summary.skipped || 0) + " · 待决定 " + pendingCount + " / 共 " + Number(summary.total || 0);
    D.$("creator-skip-pending").hidden = !choosing || !pendingCount;
    D.$("creator-skip-pending").disabled = selectionBusy;
    D.$("creator-skip-pending").textContent = "跳过未决定的 " + pendingCount + " 件";
    const canSelect = choosing && !selectionBusy;
    for (const item of current.items || []) {
      const row = D.node("label", null, "work-row row--check");
      const input = document.createElement("input");
      input.type = "checkbox";
      const work = item.work || item;
      const inLibrary = Boolean(work.entry_id);
      input.dataset.work = work.work_id;
      input.setAttribute("aria-label", `选择 ${work.title || "未命名作品"}`);
      input.checked = !inLibrary && work.decision === "selected";
      input.disabled = !canSelect || inLibrary || work.decision === "imported";
      input.addEventListener("change", async () => {
        if (selectionBusy) return;
        const decision = input.checked ? "selected" : "skipped";
        await saveSelection({decision, work_ids: input.selectionWorkIds || [work.work_id]});
        const focused = [...root.querySelectorAll("input[data-work]")].find((node) => node.dataset.work === root.dataset.focusWork);
        if (document.activeElement === document.body) focused?.focus({preventScroll: true});
      });
      const published = work.published_at ? beijingStamp(work.published_at).replace("（北京时间）", "").trim() : "";
      const duration = clockFromSeconds(work.duration_seconds);
      const isNew = item.is_new === true || item.is_new_label === "新增作品";
      const meta = [kindLabel(work), decisionText(work), isNew ? "新作品" : "", duration, published]
        .filter(Boolean)
        .join(" · ");
      const copy = D.node("span", null, "work-copy");
      copy.append(D.node("strong", work.title || "未命名作品"), D.node("small", meta));
      row.append(input, copy);
      root.append(row);
    }
    if (!current.items?.length) {
      const reading = ["queued", "inventorying", "resolving"].includes(status);
      root.append(D.node("p", reading ? "正在读取作品，请稍等自动刷新。" : "当前筛选下没有作品。"));
    }
    const total = current.total ?? pageItems.length;
    const pages = Math.max(1, Math.ceil(total / pageSize));
    D.$("creator-page").textContent = "第 " + page + " / " + pages + " 页 · 匹配 " + total + " 件";
    D.$("creator-previous").disabled = page <= 1;
    D.$("creator-next").disabled = page >= pages || current.has_more === false;
    const needsPartialConsent = current.partial && !D.$("creator-partial").checked;
    const confirm = D.$("creator-confirm");
    confirm.closest("footer").hidden = !choosing;
    D.$("creator-select-all").hidden = D.$("creator-exclude-all").hidden = !choosing;
    confirm.textContent = !pendingCount && !selectedCount ? "确认清点结果" : "确认导入所选作品";
    confirm.disabled = !canSelect || pendingCount > 0 || needsPartialConsent;
    D.$("creator-select-all").disabled = !canSelect;
    D.$("creator-exclude-all").disabled = !canSelect;
    applyFocusMode();
  }

  function lockSelectionControls(writing = false) {
    selectionBusy = true;
    D.$("creator-items").querySelectorAll("input").forEach((node) => { node.disabled = true; });
    for (const id of ["confirm", "partial", "skip-pending", "select-all", "exclude-all", "previous", "next"]) {
      D.$("creator-" + id).disabled = true;
    }
    D.$("creator-query").disabled = D.$("creator-not-imported").disabled = writing;
  }

  async function loadInventory({saved = false} = {}) {
    if (!jobId || !viewActive()) return;
    const token = generation, serial = ++requestId;
    stopPolling();
    lockSelectionControls();
    D.$("creator-reload").hidden = true;
    D.$("creator-read-error").textContent = "";
    const params = new URLSearchParams({page, limit: pageSize, query: D.$("creator-query").value});
    if (D.$("creator-not-imported").checked) params.set("not_imported", "true");
    const relevant = () => token === generation && serial === requestId && viewActive();
    let data;
    try {
      data = await D.api("/api/creator-imports/" + encodeURIComponent(jobId) + "?" + params);
      if (data.job_id && data.job_id !== jobId) throw new Error("返回的批次不匹配");
    } catch (error) {
      if (!relevant()) return;
      D.$("creator-read-error").textContent = (saved ? "选择已保存，" : "") +
        "清单读取失败，请重新加载后再操作。" + error.message;
      D.$("creator-items").replaceChildren();
      D.$("creator-selected-count").textContent = "等待重新核对选择";
      D.$("creator-page").textContent = "";
      D.$("creator-summary").textContent = "";
      D.$("creator-status").textContent = "清单暂不可用";
      D.$("creator-focus-copy").textContent = "请重新加载清单。";
      D.$("creator-reload").hidden = false;
      return;
    }
    if (!relevant()) return;
    const last = Math.max(1, Math.ceil((data.total ?? data.items.length) / pageSize));
    if (page > last) {
      page = last;
      return loadInventory({saved});
    }
    selectionBusy = false;
    current = data;
    renderInventory();
    schedule();
  }

  window.addEventListener("douku:route", async (event) => {
    clearTimeout(searchTimer);
    const path = String(event.detail.path || "").split("?")[0];
    if (path !== "/imports/creators") {
      generation += 1;
      stopPolling();
      return;
    }
    generation += 1;
    stopPolling();
    D.hideAllViews();
    D.setPage("imports-creators");
    D.setNav("imports-nav");
    D.$("imports-creators-view").classList.remove("hidden");
    document.title = "博主导入 · Dou-wiki";
    D.warnIfWorkerDown("imports-creators-view");
    const params = new URLSearchParams(location.search);
    const nextJobId = params.get("job");
    if (nextJobId !== jobId) {
      D.$("creator-partial").checked = false;
      D.$("creator-query").value = "";
      D.$("creator-not-imported").checked = true;
    }
    jobId = nextJobId;
    page = 1;
    current = null;
    for (const id of ["items", "status", "summary", "read-error", "selected-count", "page"]) {
      D.$("creator-" + id).replaceChildren();
    }
    D.$("creator-reload").hidden = D.$("creator-partial-row").hidden = true;
    D.$("creator-skip-pending").hidden = true;
    lockSelectionControls();
    applyFocusMode();
    if (jobId) await loadInventory();
    else loadCreators().catch((error) => D.toast(error.message));
  });

  D.$("creator-partial").addEventListener("change", () => {
    if (!selectionBusy && current) renderInventory();
  });
  ["creator-select-all", "creator-exclude-all"].forEach((id) => { D.$(id).title = D.$("creator-select-hint").textContent; });
  function search(delay = 0) {
    clearTimeout(searchTimer);
    stopPolling();
    requestId++;
    page = 1;
    lockSelectionControls();
    if (delay) searchTimer = setTimeout(() => loadInventory(), delay);
    else loadInventory();
  }
  D.$("creator-query").addEventListener("input", (event) => search(event.target.value ? 300 : 0));
  D.$("creator-query").addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.isComposing || !D.canUsePageKeys(event) || event.repeat) return;
    event.preventDefault();
    search();
  });
  D.$("creator-not-imported").addEventListener("change", () => search());
  D.$("creator-reload").addEventListener("click", () => loadInventory());

  async function saveSelection(body) {
    if (selectionBusy || !current || !jobId || statusOf() !== "needs_selection") return;
    const token = generation;
    lockSelectionControls(true);
    let saved = false;
    try {
      await D.api("/api/creator-imports/" + encodeURIComponent(jobId) + "/selection", {
        method: "POST", body: JSON.stringify(body),
      });
      saved = true;
    } catch (error) {
      if (token === generation) D.toast("选择未能保存，正在重新核对。" + error.message);
    }
    if (token === generation) await loadInventory({saved});
  }

  async function postBulkDecision(decision) {
    if (!jobId) {
      D.toast("先开始清点，再改选择");
      return;
    }
    await saveSelection({decision});
  }
  D.$("creator-select-all")?.addEventListener("click", () => {
    postBulkDecision("selected").catch((error) => D.toast(error.message));
  });
  D.$("creator-exclude-all")?.addEventListener("click", () => {
    postBulkDecision("skipped").catch((error) => D.toast(error.message));
  });
  D.$("creator-skip-pending").addEventListener("click", () => {
    saveSelection({decision: "skipped", pending_only: true});
  });
  D.$("creator-confirm")?.addEventListener("click", async () => {
    if (selectionBusy || D.$("creator-confirm").disabled) return;
    const token = generation;
    lockSelectionControls(true);
    try {
      const job = await D.api(`/api/creator-imports/${encodeURIComponent(jobId)}/confirm`, {
        method: "POST",
        body: JSON.stringify({accept_partial: D.$("creator-partial").checked}),
      });
      if (token !== generation) return;
      D.toast(job.status === "completed" ? "已确认清点结果。" : "已提交导入。入库后可在资料库多选文章，再创建专题。");
      D.navigate(`/jobs/${job.id}`);
    } catch (error) {
      if (token !== generation) return;
      D.toast(error.message);
      await loadInventory();
    }
  });
  D.$("creator-previous")?.addEventListener("click", async () => {
    page = Math.max(1, page - 1);
    await loadInventory();
  });
  D.$("creator-next")?.addEventListener("click", async () => {
    if (!current?.has_more || selectionBusy) return;
    page += 1;
    await loadInventory();
  });
})();
