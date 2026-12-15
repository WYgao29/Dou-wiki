(() => {
  "use strict";
  const D = window.Douku;
  const route = "/reports/creators";
  const content = D.$("creator-reports-content");
  const status = D.$("creator-reports-status");
  const refresh = D.$("creator-reports-refresh");
  const view = D.$("creator-reports-view");
  const title = D.$("creator-reports-title");
  const subscriptionHint = "把要跟踪的博主主页链接和每天的检查时间发给 Agent。";
  let request = 0;
  let creationSequence = 0;
  let pendingCreation;

  function subscription(schedule) {
    const section = D.node("section", null, "operation-section");
    section.append(D.node("h2", schedule.enabled ? "订阅已启用" : "订阅未启用"));
    if (!schedule.enabled) {
      section.append(D.node("p", subscriptionHint));
      return section;
    }
    const zone = schedule.timezone === "Asia/Shanghai" ? "北京时间" : schedule.timezone;
    const time = D.node("time", schedule.next_run_display);
    time.dateTime = schedule.next_run_at;
    const timing = D.node("p", `每天 ${schedule.daily_time}（${zone}） · 下次检查 `);
    timing.append(time);
    const profiles = D.node("details", null, "creator-report-profiles");
    const list = D.node("ul");
    for (const profile of schedule.profiles) {
      const link = D.node("a", profile.label);
      link.href = profile.url;
      const row = D.node("li");
      row.append(link);
      list.append(row);
    }
    profiles.append(D.node("summary", `订阅名单（${schedule.profiles.length}）`), list);
    section.append(timing, profiles);
    return section;
  }

  function dateLink(day, label) {
    const link = D.node("a", label, "text-button");
    link.href = route + "?report_date=" + encodeURIComponent(day);
    link.setAttribute("aria-label", `${label} ${day}`);
    link.addEventListener("click", (event) => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      D.navigate(link.pathname + link.search);
      title.focus({preventScroll: true});
    });
    return link;
  }

  function attachWorkChoices(body, candidates, picked) {
    // Only the work link at the start of a top-level item identifies a video.
    // A title can repeat, and report order may differ from candidate order.
    const rows = new Map();
    for (const row of body.querySelectorAll(":scope > ul > li")) {
      const link = row.querySelector(":scope > a:first-child, :scope > p:first-child > a:first-child");
      const url = link?.getAttribute("href");
      if (url) rows.set(url, rows.has(url) ? null : row);
    }
    const other = D.node("div", null, "report-topic-other");
    const caption = item => [item.author, item.title].filter(Boolean).join(" · ");
    const counts = new Map();
    for (const item of candidates) {
      const title = caption(item);
      counts.set(title, (counts.get(title) || 0) + 1);
    }
    const items = candidates.map(item => {
      const row = rows.get(`https://www.douyin.com/video/${item.work_id}`);
      const text = caption(item);
      const title = counts.get(text) > 1 ? `${text} · 作品 ${item.work_id}` : text;
      const label = D.node("label", null, "report-topic-check");
      const check = D.node("input");
      check.type = "checkbox";
      check.name = "entry_id";
      check.value = item.entry_id;
      check.checked = picked.has(item.entry_id);
      check.setAttribute("aria-label", `选入专题：${title}`);
      const status = D.node("small", "", "report-topic-state");
      status.id = `report-state-${item.entry_id}`;
      check.setAttribute("aria-describedby", status.id);
      label.append(check);
      if (row) {
        row.classList.add("report-topic-work");
        row.prepend(label);
        const headline = row.querySelector(":scope > p") || row;
        headline.insertBefore(status, headline.querySelector(":scope > ul"));
      } else {
        // Older reports may lack a usable work link. Keep those entries selectable.
        label.append(D.node("span", title), status);
        other.append(label);
      }
      return {check, status, title};
    });
    return {items, other};
  }

  function topicPicker(report, body) {
    const previous = content.querySelector(".report-topic-picker");
    const draft = previous?.dataset.reportDate === report.report_date ? new FormData(previous) : null;
    const picked = new Set(draft?.getAll("entry_id"));
    const form = D.node("form", null, "report-topic-picker");
    form.dataset.reportDate = report.report_date;
    const toolbar = D.node("div", null, "report-topic-toolbar");
    const preview = D.node("details");
    const summary = D.node("summary");
    const count = D.node("span");
    count.setAttribute("aria-live", "polite");
    summary.append("选入专题 · ", count);
    const selection = D.node("ul");
    preview.append(summary, selection);
    const choices = D.node("select");
    choices.name = "topic_id";
    choices.setAttribute("aria-label", "目标专题");
    const topics = report.topic_options || [];
    if (topics.length) choices.add(new Option("选择专题", ""));
    for (const topic of topics) choices.add(new Option(topic.title, topic.id));
    choices.add(new Option("新建专题", "new"));
    const name = D.node("input");
    name.name = "topic_title";
    const target = draft?.get("topic_id");
    if (target === "new" || topics.some(topic => topic.id === target)) {
      choices.value = target;
      name.value = draft.get("topic_title") || "";
    }
    name.placeholder = "专题名称";
    name.setAttribute("aria-label", "专题名称");
    name.maxLength = 200;
    name.addEventListener("keydown", event => {
      if (event.key === "Enter" && !event.isComposing) event.preventDefault();
    });
    const message = D.node("p", "", "hint-copy");
    message.setAttribute("role", "status");
    const submit = D.node("button", "加入专题", "primary-button");
    submit.type = "submit";
    const {items, other} = attachWorkChoices(body, report.topic_candidates, picked);
    const selected = () => items.filter(({check}) => check.checked);
    form.addEventListener("focusin", ({target}) => {
      if (toolbar.contains(target)) return;
      // Let native tab scrolling finish before measuring the expandable sticky toolbar.
      requestAnimationFrame(() => {
        if (!target.matches(":focus-visible")) return;
        const main = D.$("main-content");
        const top = toolbar.getBoundingClientRect().bottom + 6;
        const bottom = main.getBoundingClientRect().bottom - 6;
        const rect = target.getBoundingClientRect();
        if (rect.top < top) main.scrollTop -= top - rect.top;
        else if (rect.bottom > bottom) main.scrollTop += rect.bottom - bottom;
      });
    });
    let busy = false;
    function update() {
      const existing = topics.find(topic => topic.id === choices.value)?.existing || {};
      const create = choices.value === "new";
      name.hidden = !create;
      choices.disabled = name.disabled = busy;
      for (const {check, status} of items) {
        const included = Object.hasOwn(existing, check.value);
        if (included) check.checked = false;
        check.disabled = busy || included;
        status.textContent = included ? (existing[check.value] ? "已加入" : "已停用") : "";
      }
      const chosen = selected();
      count.textContent = `已选 ${chosen.length} 篇`;
      selection.replaceChildren(...(chosen.length
        ? chosen.map(item => D.node("li", item.title))
        : [D.node("li", "在下方勾选已入库的作品。")]));
      submit.disabled = busy || !chosen.length || !choices.value || (create && !name.value.trim());
      submit.textContent = busy ? "正在加入…" : (create ? "新建并加入" : "加入专题");
    }
    form.addEventListener("input", () => {
      preview.open = false;
      message.textContent = "";
      update();
    });
    form.addEventListener("submit", async event => {
      event.preventDefault();
      if (submit.disabled) return;
      const id = choices.value;
      const create = id === "new";
      const ids = selected().map(item => item.check.value);
      const payload = {report_date: report.report_date};
      if (create) {
        Object.assign(payload, {title: name.value.trim(), entry_ids: ids});
        const body = JSON.stringify(payload);
        if (pendingCreation?.body !== body) {
          pendingCreation = {body, id: `${D.clientId}-topic-${++creationSequence}`};
        }
        payload.request_id = pendingCreation.id;
      } else {
        payload.sources = ids.map(entry_id => ({entry_id}));
      }
      const current = request;
      busy = true;
      refresh.disabled = true;
      update();
      message.textContent = "";
      try {
        const url = create ? "/api/topics" : `/api/topics/${encodeURIComponent(id)}/sources`;
        const result = await D.api(url, {
          method: create ? "POST" : "PUT",
          body: JSON.stringify(payload),
        });
        if (create && pendingCreation?.id === payload.request_id) pendingCreation = null;
        if (current === request && form.isConnected) D.navigate("/topics/" + encodeURIComponent(result.topic.id));
      } catch (error) {
        busy = false;
        update();
        message.textContent = error.message;
      } finally {
        if (current === request) refresh.disabled = false;
      }
    });
    toolbar.append(preview, choices, name, submit, message);
    form.append(toolbar, body);
    if (other.childElementCount) {
      other.prepend(D.node("h3", "其他已入库作品"));
      form.append(other);
    }
    update();
    return form;
  }

  function period(report, dates) {
    const section = D.node("section", null, "operation-section");
    const header = D.node("header");
    const heading = D.node("div");
    const day = D.node("time", report.report_date);
    day.dateTime = report.report_date;
    const name = D.node("h2", null, "creator-report-title");
    name.append(day);
    heading.append(name);
    if (report.status_label) heading.append(D.node("span", report.status_label, "hint-copy"));
    header.append(heading);
    const navigation = D.node("nav", null, "creator-report-dates");
    navigation.setAttribute("aria-label", "浏览往期日报");
    if (dates.previous) navigation.append(dateLink(dates.previous, "上一期"));
    if (dates.next) navigation.append(dateLink(dates.next, "下一期"));
    if (dates.latest && dates.latest !== report.report_date && dates.latest !== dates.next) {
      navigation.append(dateLink(dates.latest, "最近一期"));
    }
    if (navigation.childElementCount) header.append(navigation);
    section.append(header);
    if (!report.status_label) {
      section.append(D.node("p", report.message, "hint-copy"));
      return section;
    }
    const body = D.node("div", null, "article-body creator-report-body");
    body.innerHTML = report.html;
    section.append(report.topic_candidates?.length ? topicPicker(report, body) : body);
    if (report.message) section.append(D.node("p", report.message, "hint-copy"));
    if (report.path) {
      const copy = D.node("button", "复制日报路径", "secondary-button");
      copy.type = "button";
      copy.addEventListener("click", () => D.copyText(report.path, "已复制日报路径"));
      section.append(copy);
    }
    return section;
  }

  function render({schedule, report, dates}) {
    const sections = [];
    if (schedule.enabled || dates.latest) sections.push(subscription(schedule));
    if (report.report_date) {
      sections.push(period(report, dates));
    } else {
      const [heading, copy] = schedule.enabled
        ? ["尚未生成首期日报", "首次检查完成后，日报会显示在这里。"]
        : ["尚未启用博主日报", subscriptionHint];
      sections.push(D.emptyState(heading, copy, null, null, "file-text"));
    }
    content.replaceChildren(...sections);
  }

  async function load() {
    const current = ++request;
    const isCurrent = () => current === request && location.pathname === route;
    const day = new URLSearchParams(location.search).get("report_date");
    const query = day ? "?report_date=" + encodeURIComponent(day) : "";
    status.textContent = "正在载入日报…";
    content.setAttribute("aria-busy", "true");
    content.inert = true;
    refresh.disabled = true;
    try {
      const data = await D.api("/api" + route + query);
      if (!isCurrent()) return;
      render(data);
      status.textContent = "";
    } catch (error) {
      if (!isCurrent()) return;
      status.textContent = error.status === 422
        ? "日报日期无效。请从左侧重新打开博主日报。"
        : "暂时无法载入博主日报。请刷新重试。";
    } finally {
      if (isCurrent()) {
        content.removeAttribute("aria-busy");
        content.inert = false;
        refresh.disabled = false;
      }
    }
  }

  refresh.addEventListener("click", load);
  window.addEventListener("douku:route", ({detail: {path}}) => {
    if (path !== route) {
      request++;
      return;
    }
    D.hideAllViews();
    D.setNav("creator-reports-nav");
    D.$("creator-reports-nav").setAttribute("aria-current", "page");
    D.setPage("creator-reports");
    view.classList.remove("hidden");
    document.title = "博主日报 · Dou-wiki";
    D.$("main-content").scrollTop = 0;
    content.replaceChildren();
    load();
  });
})();
