(() => {
  "use strict";

  const API = "/api";
  const $ = (selector) => document.querySelector(selector);
  const state = {
    runs: [], findings: [], schedules: [], selectedRun: null, selectedSchedule: null,
    scheduleHistorySeq: 0, scheduleReportSeq: 0, requestSeq: 0,
    graphNodes: [], graphEdges: [], nodeById: new Map(), edgeById: new Map(),
    selectedNode: null, zoom: 1, panX: 0, panY: 0, drag: null, dragged: false,
    monitoringJobs: new Set(),
  };

  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (className) node.className = className;
    return node;
  }

  function svgElement(tag, attrs = {}) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
    return node;
  }

  function errorText(error) {
    if (error && error.status) return `HTTP ${error.status}: ${error.message}`;
    return error && error.message ? error.message : String(error);
  }

  async function api(path, options = {}) {
    let response;
    try {
      response = await fetch(`${API}${path}`, {
        ...options,
        headers: { "Accept": "application/json", ...(options.body ? { "Content-Type": "application/json" } : {}), ...(options.headers || {}) },
      });
    } catch (error) {
      const wrapped = new Error(`Could not reach ${API}${path}: ${error.message}`);
      wrapped.endpoint = `${API}${path}`;
      throw wrapped;
    }
    const raw = await response.text();
    let data;
    try {
      data = raw ? JSON.parse(raw) : {};
    } catch {
      data = { error: raw.slice(0, 400) || "Response was not JSON" };
    }
    if (!response.ok) {
      const wrapped = new Error(data.error || response.statusText || "Request failed");
      wrapped.status = response.status;
      wrapped.endpoint = `${API}${path}`;
      throw wrapped;
    }
    return data;
  }

  function setBlock(selector, title, detail, kind = "empty") {
    const box = $(selector);
    box.replaceChildren();
    box.className = box.id === "graph-empty" ? "graph-empty" : "empty-block";
    const strong = element("strong", title);
    strong.style.display = "block";
    strong.style.color = box.id === "graph-empty"
      ? "var(--void-ink)"
      : kind === "error" ? "var(--bad)" : "var(--ink)";
    box.append(strong, document.createTextNode(detail));
    box.hidden = false;
  }

  function endpointNote(error, fallback) {
    const endpoint = error.endpoint || fallback;
    return `${endpoint} returned an error. ${errorText(error)}`;
  }

  function dateLabel(value) {
    if (!value) return "—";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return value;
    return new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" }).format(date);
  }

  function chip(label, kind, claim = false) {
    const badge = element("span", label, "chip");
    badge.dataset[claim ? "claim" : "kind"] = kind || "unknown";
    return badge;
  }

  async function loadHealth() {
    const dot = $("#api-dot");
    const status = $("#api-status");
    try {
      const result = await api("/health");
      dot.dataset.state = "ok";
      status.textContent = `API online · ${result.status || "ok"}`;
      $("#api-address").textContent = `${API} · same-origin proxy`;
    } catch (error) {
      dot.dataset.state = "error";
      status.textContent = "API unavailable";
      $("#api-address").textContent = errorText(error);
    }
  }

  async function loadRuns() {
    const box = $("#runs-state");
    box.hidden = false;
    box.textContent = "Loading GET /api/jobs?limit=100…";
    $("#runs-table-wrap").hidden = true;
    try {
      const response = await api("/jobs?limit=100");
      state.runs = Array.isArray(response.jobs) ? response.jobs : [];
      $("#runs-count").textContent = `${state.runs.length} ${state.runs.length === 1 ? "run" : "runs"}`;
      renderRuns();
      if (!state.runs.length) {
        setBlock("#runs-state", "No collection runs yet", "The API returned an empty job list. Start a task when a source adapter is available.");
        if (state.selectedRun !== null) clearSelection();
      } else {
        box.hidden = true;
        $("#runs-table-wrap").hidden = false;
        const selectedExists = state.runs.some((run) => Number(run.id) === Number(state.selectedRun));
        if (!selectedExists) selectRun(state.runs[0].id);
      }
    } catch (error) {
      $("#runs-count").textContent = "unavailable";
      setBlock("#runs-state", "Could not load collection runs", endpointNote(error, "/api/jobs?limit=100"), "error");
    }
  }

  function renderRuns() {
    const tbody = $("#runs-body");
    tbody.replaceChildren();
    for (const run of state.runs) {
      const row = element("tr");
      row.dataset.run = String(run.id);
      row.setAttribute("aria-selected", Number(run.id) === Number(state.selectedRun) ? "true" : "false");
      const idCell = element("td");
      const select = element("button", `#${run.id}`, "run-link");
      select.type = "button";
      select.setAttribute("aria-label", `Inspect collection run ${run.id}: ${run.query || "no query"}`);
      select.addEventListener("click", () => selectRun(run.id));
      select.style.background = "none";
      select.style.border = "0";
      select.style.padding = "0";
      select.style.cursor = "pointer";
      idCell.append(select);
      const query = element("td", run.query || "(no query)");
      const status = element("td");
      status.append(chip(run.status || "unknown", run.status || "unknown"));
      const profile = element("td", run.profile || "—");
      profile.dataset.optional = "true";
      profile.style.fontFamily = "var(--mono)";
      profile.style.fontSize = "12px";
      const started = element("td", dateLabel(run.started_at));
      started.dataset.optional = "true";
      started.style.fontSize = "13px";
      const pages = element("td", run.pages_fetched ?? 0, "num");
      for (const cell of [idCell, query, status, profile, started, pages]) row.append(cell);
      tbody.append(row);
    }
  }

  function clearSelection() {
    state.selectedRun = null;
    state.requestSeq++;
    $("#task-label").textContent = "no run selected";
    $("#results-count").textContent = "select a run";
    $("#graph-count").textContent = "select a run";
    setBlock("#task-state", "Select a collection run", "Choose a run above to inspect its status and stored counts.");
    setBlock("#results-state", "No run selected", "Results for the selected run will appear here with their source URLs and evidence ids.");
    setBlock("#graph-empty", "Graph not populated", "Select a run. Nodes and links are drawn only from its API results, stored evidence rows and cited findings.");
    $("#graph-svg").hidden = true;
    $("#graph-tools").hidden = true;
    $("#node-panel").hidden = true;
    $("#results-list").hidden = true;
    renderRuns();
  }

  async function selectRun(runId) {
    state.selectedRun = Number(runId);
    const seq = ++state.requestSeq;
    state.selectedNode = null;
    renderRuns();
    $("#task-label").textContent = `run #${runId}`;
    $("#results-count").textContent = "loading";
    $("#graph-count").textContent = "loading";
    setBlock("#task-state", `Loading run #${runId}`, `GET /api/jobs/${runId}…`);
    setBlock("#results-state", `Loading results for run #${runId}`, `GET /api/jobs/${runId}/results…`);
    setBlock("#graph-empty", "Loading graph sources", `GET /api/jobs/${runId}/results and cited finding records…`);
    $("#graph-svg").hidden = true;
    $("#graph-tools").hidden = true;
    $("#node-panel").hidden = true;

    const [reportResult, resultsResult] = await Promise.allSettled([
      api(`/jobs/${runId}`), api(`/jobs/${runId}/results`),
    ]);
    if (seq !== state.requestSeq) return;

    if (reportResult.status === "fulfilled") renderTask(reportResult.value);
    else setBlock("#task-state", "Could not load task report", endpointNote(reportResult.reason, `/api/jobs/${runId}`), "error");

    if (resultsResult.status === "fulfilled") {
      const payload = resultsResult.value;
      const videos = Array.isArray(payload.videos) ? payload.videos : [];
      const evidenceMap = await loadCommentEvidence(videos, Number(runId));
      if (seq !== state.requestSeq) return;
      renderResults(videos, runId);
      await renderGraph(runId, videos, evidenceMap);
      if (seq !== state.requestSeq) return;
    } else {
      $("#results-count").textContent = "unavailable";
      setBlock("#results-state", "Could not load stored records", endpointNote(resultsResult.reason, `/api/jobs/${runId}/results`), "error");
      renderGraph(runId, [], new Map(), resultsResult.reason);
    }
  }

  function renderTask(payload) {
    const run = payload.run || {};
    const box = $("#task-state");
    box.className = "";
    box.replaceChildren();
    const note = element("p", payload.coverage_note || "No coverage note was returned.", "task-note");
    box.append(note);
    const counts = payload.corpus_counts || {};
    const metrics = element("ul", undefined, "metrics");
    for (const [key, label] of [["evidence_for_run", "evidence this run"], ["video", "videos in corpus"], ["comment", "comments in corpus"], ["finding", "findings in corpus"]]) {
      const item = element("li");
      item.append(element("span", label, "k"), element("span", payload[key] ?? counts[key] ?? 0, "v"));
      metrics.append(item);
    }
    box.append(metrics);
    const summary = element("p", undefined, "task-note");
    summary.append(chip(run.status || "unknown", run.status || "unknown"), document.createTextNode(`  ${run.query || "(no query)"} · ${run.profile || "profile unknown"} · ${run.pages_fetched ?? 0} pages`));
    box.append(summary);
    const jobStatus = payload.job && payload.job.status;
    if (jobStatus === "queued" || jobStatus === "running") {
      const actions = element("div", undefined, "task-actions");
      const cancel = element("button", "Cancel job", "btn btn-ghost");
      cancel.type = "button";
      cancel.addEventListener("click", async () => {
        cancel.disabled = true;
        try {
          await api(`/jobs/${run.id}`, { method: "DELETE" });
          await selectRun(run.id);
        } catch (error) {
          cancel.disabled = false;
          setBlock("#task-state", "Could not cancel job", endpointNote(error, `/api/jobs/${run.id}`), "error");
        }
      });
      actions.append(cancel);
      box.append(actions);
    }
    if (run.error) {
      const alert = element("div", undefined, "notice");
      alert.dataset.kind = run.status === "partial" ? "partial" : "failed";
      alert.setAttribute("role", "alert");
      alert.append(element("strong", run.status === "partial" ? "PARTIAL RUN · recorded error" : "RUN ERROR"), element("code", run.error));
      box.append(alert);
    }
    const started = element("p", `Started ${dateLabel(run.started_at)}${run.finished_at ? ` · finished ${dateLabel(run.finished_at)}` : ""}`, "hint");
    box.append(started);
  }

  function safeLink(url, label) {
    const anchor = element("a", label);
    try {
      const parsed = new URL(url);
      if (parsed.protocol === "https:" || parsed.protocol === "http:") {
        anchor.href = parsed.href;
        anchor.target = "_blank";
        anchor.rel = "noopener noreferrer";
        anchor.referrerPolicy = "no-referrer";
      } else {
        anchor.textContent = `${label} (unsafe URL omitted)`;
      }
    } catch {
      anchor.textContent = `${label} (invalid URL)`;
    }
    return anchor;
  }

  function renderResults(videos, runId) {
    const list = $("#results-list");
    list.replaceChildren();
    $("#results-count").textContent = `${videos.length} ${videos.length === 1 ? "video" : "videos"} · run #${runId}`;
    if (!videos.length) {
      list.hidden = true;
      setBlock("#results-state", "No stored video results", `GET /api/jobs/${runId}/results returned an empty video list for this run.`);
      return;
    }
    $("#results-state").hidden = true;
    list.hidden = false;
    for (const video of videos) {
      const item = element("li", undefined, "video");
      const header = element("div", undefined, "video-head");
      header.append(element("span", `video #${video.id}`, "vid"));
      header.append(element("span", video.author ? `@${video.author}` : "author not recorded", "author"));
      item.append(header);
      if (video.description) item.append(element("p", video.description, "video-desc"));
      const meta = element("div", undefined, "video-meta");
      meta.append(element("span", `source: ${video.source || "unknown"}`));
      if (video.published_at) meta.append(element("span", `published: ${dateLabel(video.published_at)}`));
      const evidenceIds = Array.isArray(video.evidence_ids) ? video.evidence_ids : [];
      meta.append(element("span", `evidence ids: ${evidenceIds.length ? evidenceIds.map((id) => `#${id}`).join(", ") : "none returned"}`));
      if (video.url) meta.append(safeLink(video.url, "open source ↗"));
      item.append(meta);
      const comments = Array.isArray(video.comments) ? video.comments : [];
      if (comments.length) {
        const sublist = element("ul", undefined, "comments");
        for (const comment of comments) {
          const li = element("li");
          if (comment.parent_source_id) li.dataset.parent = comment.parent_source_id;
          const text = element("div");
          text.append(element("span", comment.author ? `@${comment.author}` : "author not recorded", "who"), document.createTextNode(comment.text || "(empty comment)"));
          const detail = element("span", `comment #${comment.id} · ${comment.like_count ?? "—"} likes`, "cm");
          li.append(text, detail);
          sublist.append(li);
        }
        item.append(sublist);
      } else {
        item.append(element("p", "No comments were stored for this video.", "hint"));
      }
      list.append(item);
    }
  }

  async function loadCommentEvidence(videos, runId) {
    const ids = videos.flatMap((video) => (Array.isArray(video.comments) ? video.comments : []).map((comment) => Number(comment.id)));
    const uniqueIds = [...new Set(ids.filter(Number.isFinite))];
    const pairs = await Promise.all(uniqueIds.map(async (id) => {
      try {
        const response = await api(`/evidence/comment/${id}`);
        return [id, (response.evidence || []).filter((row) => Number(row.run_id) === Number(runId))];
      } catch {
        // Missing evidence endpoint responses do not fabricate citations; the
        // comment remains a real stored comment, without a citation graph edge.
        return [id, []];
      }
    }));
    return new Map(pairs);
  }

  async function loadFindings() {
    const box = $("#findings-state");
    box.hidden = false;
    box.textContent = "Loading GET /api/findings…";
    $("#findings-list").hidden = true;
    try {
      const response = await api("/findings");
    state.findings = Array.isArray(response.findings) ? response.findings : [];
      renderFindings();
      if (state.selectedRun !== null && state.currentVideos) {
        await renderGraph(state.selectedRun, state.currentVideos, state.currentEvidence || new Map());
      }
    } catch (error) {
      $("#findings-count").textContent = "unavailable";
      setBlock("#findings-state", "Could not load findings", endpointNote(error, "/api/findings"), "error");
      state.findings = [];
      if (state.selectedRun !== null && state.currentVideos) {
        await renderGraph(state.selectedRun, state.currentVideos, state.currentEvidence || new Map());
      }
    }
  }

  function renderFindings() {
    const list = $("#findings-list");
    list.replaceChildren();
    $("#findings-count").textContent = `${state.findings.length} ${state.findings.length === 1 ? "finding" : "findings"}`;
    if (!state.findings.length) {
      list.hidden = true;
      setBlock("#findings-state", "No cited findings recorded", "GET /api/findings returned an empty list. Findings are not generated by this interface.");
      return;
    }
    $("#findings-state").hidden = true;
    list.hidden = false;
    for (const finding of state.findings) {
      const item = element("li", undefined, "finding");
      const main = element("div");
      main.append(chip(finding.claim_type || "unknown", finding.claim_type || "unknown", true));
      main.append(element("p", finding.statement || "(empty statement)", "stmt"));
      const topic = element("span", `topic: ${finding.topic || "not recorded"}`, "hint");
      topic.style.fontFamily = "var(--mono)";
      main.append(topic);
      if (finding.confidence !== null && finding.confidence !== undefined) {
        const confidence = element("span", ` · confidence ${finding.confidence}`, "hint");
        confidence.style.display = "inline";
        topic.append(confidence);
      }
      const citations = element("ul", undefined, "cites");
      const evidence = Array.isArray(finding.evidence) ? finding.evidence : [];
      if (!evidence.length) citations.append(element("li", "No evidence rows returned"));
      for (const row of evidence) {
        const li = element("li");
        li.dataset.evidenceFocus = String(row.id);
        li.append(element("span", `evidence #${row.id} · ${row.object_type} #${row.object_id} · ${row.source || "source unknown"}`));
        if (row.source_url) li.append(document.createTextNode(" · "), safeLink(row.source_url, "source"));
        if (row.quote) li.append(element("div", `“${row.quote}”`, "hint"));
        citations.append(li);
      }
      item.append(main, citations);
      list.append(item);
    }
  }

  async function loadSchedules() {
    const box = $("#schedules-state");
    box.hidden = false;
    box.textContent = "Loading GET /api/schedules…";
    $("#schedules-table-wrap").hidden = true;
    try {
      const response = await api("/schedules?limit=50");
      state.schedules = Array.isArray(response.schedules) ? response.schedules : [];
      $("#schedules-count").textContent = `${state.schedules.length} ${state.schedules.length === 1 ? "schedule" : "schedules"}`;
      renderSchedules();
      if (!state.schedules.length) {
        state.selectedSchedule = null;
        clearScheduleHistory("No saved schedules yet", "Create one above to begin recording periodic runs.");
      } else {
        box.hidden = true;
        $("#schedules-table-wrap").hidden = false;
        const selected = state.schedules.find((schedule) => Number(schedule.id) === Number(state.selectedSchedule));
        void selectSchedule(selected ? selected.id : state.schedules[0].id);
      }
    } catch (error) {
      $("#schedules-count").textContent = "unavailable";
      setBlock("#schedules-state", "Could not load schedules", endpointNote(error, "/api/schedules?limit=50"), "error");
    }
  }

  function scheduleButton(label, action, ariaLabel, disabled = false) {
    const button = element("button", label, "btn btn-ghost");
    button.type = "button";
    button.setAttribute("aria-label", ariaLabel);
    button.disabled = disabled;
    button.addEventListener("click", action);
    return button;
  }

  function renderSchedules() {
    const tbody = $("#schedules-body");
    tbody.replaceChildren();
    for (const schedule of state.schedules) {
      const row = element("tr");
      row.dataset.schedule = String(schedule.id);
      row.setAttribute("aria-selected", Number(schedule.id) === Number(state.selectedSchedule) ? "true" : "false");
      const idCell = element("td");
      const idButton = scheduleButton(`#${schedule.id}`, () => selectSchedule(schedule.id), `Show history for schedule ${schedule.id}`);
      idButton.classList.remove("btn", "btn-ghost");
      idButton.classList.add("run-link");
      idCell.append(idButton);
      const queryCell = element("td");
      queryCell.append(element("div", schedule.query || "(no query)"));
      if (schedule.configured_adapter_match === false) {
        queryCell.append(element("span", "Configured source differs; enable/run is blocked.", "hint"));
      }
      const stateCell = element("td");
      stateCell.append(chip(schedule.enabled ? "enabled" : "paused", schedule.enabled ? "succeeded" : "unknown"));
      const detailCell = element("td", `${schedule.profile || "—"} · ${schedule.interval_seconds ?? "—"}s`);
      detailCell.dataset.optional = "true";
      const nextCell = element("td", dateLabel(schedule.next_run_at));
      nextCell.dataset.optional = "true";
      const sourceCell = element("td");
      sourceCell.append(chip(schedule.source || "unknown", schedule.source || "unknown"));
      const actionsCell = element("td");
      const actions = element("div", undefined, "schedule-actions");
      actions.append(scheduleButton("History", () => selectSchedule(schedule.id), `Show run history for schedule ${schedule.id}`));
      const toggle = scheduleButton(
        schedule.enabled ? "Pause" : "Enable",
        () => toggleSchedule(schedule),
        `${schedule.enabled ? "Pause" : "Enable"} schedule ${schedule.id}`,
        schedule.configured_adapter_match === false && !schedule.enabled,
      );
      actions.append(toggle);
      actions.append(scheduleButton(
        "Run now",
        () => runSchedule(schedule),
        `Run schedule ${schedule.id} now`,
        schedule.configured_adapter_match === false,
      ));
      actionsCell.append(actions);
      for (const cell of [idCell, queryCell, stateCell, detailCell, nextCell, sourceCell, actionsCell]) row.append(cell);
      tbody.append(row);
    }
  }

  function clearScheduleHistory(title, detail) {
    state.scheduleHistorySeq++;
    state.scheduleReportSeq++;
    $("#schedule-history-count").textContent = "no schedule selected";
    $("#schedule-history-table-wrap").hidden = true;
    $("#schedule-report-wrap").hidden = true;
    setBlock("#schedule-history-state", title, detail);
  }

  async function selectSchedule(scheduleId) {
    const id = Number(scheduleId);
    if (!Number.isSafeInteger(id) || id < 1) return;
    state.selectedSchedule = id;
    const seq = ++state.scheduleHistorySeq;
    state.scheduleReportSeq++;
    renderSchedules();
    $("#schedule-history-heading").textContent = `Run journal · schedule #${id}`;
    $("#schedule-history-count").textContent = "loading";
    $("#schedule-history-table-wrap").hidden = true;
    $("#schedule-report-wrap").hidden = true;
    setBlock("#schedule-history-state", `Loading schedule #${id}`, `GET /api/schedules/${id}/history…`);
    try {
      const history = await api(`/schedules/${id}/history?limit=100`);
      if (seq !== state.scheduleHistorySeq) return;
      renderScheduleHistory(history);
    } catch (error) {
      if (seq !== state.scheduleHistorySeq) return;
      $("#schedule-history-count").textContent = "unavailable";
      setBlock("#schedule-history-state", "Could not load run journal", endpointNote(error, `/api/schedules/${id}/history`), "error");
    }
  }

  function renderScheduleHistory(history) {
    const runs = Array.isArray(history.runs) ? history.runs : [];
    const summary = history.summary || { total: runs.length };
    const statusSummary = Object.entries(summary)
      .filter(([key]) => key !== "total")
      .map(([key, count]) => `${key} ${count}`)
      .join(" · ");
    $("#schedule-history-count").textContent = `${summary.total ?? runs.length} runs${statusSummary ? ` · ${statusSummary}` : ""}`;
    $("#schedule-history-note").textContent = history.coverage_note || "No coverage note was returned.";
    const tbody = $("#schedule-history-body");
    tbody.replaceChildren();
    if (!runs.length) {
      $("#schedule-history-table-wrap").hidden = true;
      setBlock("#schedule-history-state", "No runs recorded", "This schedule has no recorded runs yet. Use Run now or wait until its next due time.");
      return;
    }
    $("#schedule-history-state").hidden = true;
    $("#schedule-history-table-wrap").hidden = false;
    for (const run of runs) {
      const row = element("tr");
      const idCell = element("td", `#${run.run_id}`);
      idCell.style.fontFamily = "var(--mono)";
      const triggerCell = element("td", run.trigger || "unknown");
      const statusCell = element("td");
      statusCell.append(chip(run.status || "unknown", run.status || "unknown"));
      if (run.error) statusCell.append(element("span", String(run.error), "hint"));
      const startedCell = element("td", dateLabel(run.started_at || run.scheduled_for));
      startedCell.dataset.optional = "true";
      const pagesCell = element("td", run.pages_fetched ?? 0, "num");
      pagesCell.dataset.optional = "true";
      const evidenceCell = element("td", run.evidence_count ?? 0, "num");
      const reportCell = element("td");
      reportCell.append(scheduleButton("Open report", () => loadScheduleReport(run), `Open report for run ${run.run_id}`));
      for (const cell of [idCell, triggerCell, statusCell, startedCell, pagesCell, evidenceCell, reportCell]) row.append(cell);
      tbody.append(row);
    }
  }

  async function toggleSchedule(schedule) {
    const enabled = !Boolean(schedule.enabled);
    try {
      await api(`/schedules/${Number(schedule.id)}/enabled`, {
        method: "POST", body: JSON.stringify({ enabled }),
      });
      const msg = $("#schedule-form-message");
      msg.dataset.kind = "ok";
      msg.textContent = `Schedule #${schedule.id} ${enabled ? "enabled" : "paused"}.`;
      await loadSchedules();
    } catch (error) {
      const msg = $("#schedule-form-message");
      msg.dataset.kind = "error";
      msg.textContent = endpointNote(error, `/api/schedules/${schedule.id}/enabled`);
    }
  }

  async function runSchedule(schedule) {
    const msg = $("#schedule-form-message");
    try {
      const response = await api(`/schedules/${Number(schedule.id)}/run`, { method: "POST" });
      const jobId = Number(response.job_id);
      msg.dataset.kind = "ok";
      msg.textContent = `Scheduled search queued: run #${jobId} · source ${response.source || "unknown"}.`;
      await loadSchedules();
      if (jobId) void monitorScheduleJob(schedule.id, jobId);
    } catch (error) {
      msg.dataset.kind = "error";
      msg.textContent = endpointNote(error, `/api/schedules/${schedule.id}/run`);
    }
  }

  const monitoringScheduleJobs = new Set();

  async function monitorScheduleJob(scheduleId, jobId) {
    const key = `${Number(scheduleId)}:${Number(jobId)}`;
    if (monitoringScheduleJobs.has(key)) return;
    monitoringScheduleJobs.add(key);
    try {
      while (true) {
        await new Promise((resolve) => setTimeout(resolve, 1000));
        const report = await api(`/jobs/${Number(jobId)}`);
        if (report.job && report.job.terminal) {
          const msg = $("#schedule-form-message");
          msg.dataset.kind = report.job.status === "succeeded" ? "ok" : "error";
          msg.textContent = `Run #${jobId} finished: ${report.job.status}.`;
          await loadSchedules();
          return;
        }
      }
    } catch (error) {
      const msg = $("#schedule-form-message");
      msg.dataset.kind = "error";
      msg.textContent = endpointNote(error, `/api/jobs/${jobId}`);
    } finally {
      monitoringScheduleJobs.delete(key);
    }
  }

  async function loadScheduleReport(historyRun) {
    const scheduleId = Number(state.selectedSchedule);
    const reportSeq = ++state.scheduleReportSeq;
    const runId = Number(historyRun.run_id);
    const wrap = $("#schedule-report-wrap");
    const content = $("#schedule-report-content");
    wrap.hidden = false;
    content.hidden = true;
    $("#schedule-report-label").textContent = `run #${runId}`;
    setBlock("#schedule-report-state", `Loading report for run #${runId}`, `GET /api/jobs/${runId} and GET /api/jobs/${runId}/results…`);
    const [reportResult, resultsResult] = await Promise.allSettled([
      api(`/jobs/${runId}`), api(`/jobs/${runId}/results`),
    ]);
    if (reportSeq !== state.scheduleReportSeq || scheduleId !== state.selectedSchedule) return;
    if (reportResult.status === "rejected") {
      setBlock("#schedule-report-state", "Could not load run report", endpointNote(reportResult.reason, `/api/jobs/${runId}`), "error");
      return;
    }
    const payload = reportResult.value;
    const run = payload.run || {};
    const meta = run.meta && typeof run.meta === "object" ? run.meta : {};
    const info = element("dl", undefined, "schedule-report-meta");
    const add = (label, value) => {
      if (value === null || value === undefined || value === "") return;
      info.append(element("dt", label), element("dd", String(value)));
    };
    add("query", run.query);
    add("status", run.status);
    add("trigger", historyRun.trigger);
    add("source", run.source || historyRun.source || "unknown");
    add("profile", run.profile);
    add("started", dateLabel(run.started_at || historyRun.scheduled_for));
    add("finished", dateLabel(run.finished_at));
    add("pages fetched", run.pages_fetched ?? historyRun.pages_fetched ?? 0);
    add("evidence rows", payload.evidence_for_run ?? historyRun.evidence_count ?? 0);
    add("adapter note", meta.adapter_note);
    if (meta.provenance && typeof meta.provenance === "object") {
      add("source provenance", Object.entries(meta.provenance).map(([key, value]) => `${key}: ${value}`).join(" · "));
    }
    add("coverage", payload.coverage_note || historyRun.coverage_note);
    if (run.error) add("error", run.error);
    content.replaceChildren(info);
    if (resultsResult.status === "fulfilled") {
      const videos = Array.isArray(resultsResult.value.videos) ? resultsResult.value.videos : [];
      const resultsHeading = element("strong", `Stored video records · ${videos.length}`);
      content.append(resultsHeading);
      if (videos.length) {
        const list = element("ul", undefined, "schedule-report-videos");
        for (const video of videos) {
          const item = element("li");
          item.append(element("span", `video #${video.id} · ${video.author || "author not recorded"} · ${(video.comments || []).length} comments`));
          if (video.description) item.append(document.createTextNode(` — ${video.description}`));
          if (video.url) item.append(document.createTextNode(" · "), safeLink(video.url, "source"));
          list.append(item);
        }
        content.append(list);
      }
    } else {
      content.append(element("p", endpointNote(resultsResult.reason, `/api/jobs/${runId}/results`), "hint"));
    }
    const details = element("details");
    details.append(element("summary", "Recorded run metadata"));
    const pre = element("pre");
    pre.textContent = JSON.stringify(meta, null, 2);
    details.append(pre);
    content.append(details);
    $("#schedule-report-state").hidden = true;
    content.hidden = false;
  }

  async function submitSchedule(event) {
    event.preventDefault();
    const query = $("#schedule-query").value.trim();
    const profile = $("#schedule-profile").value;
    const intervalSeconds = Number($("#schedule-interval").value);
    const enabled = $("#schedule-enabled").checked;
    const msg = $("#schedule-form-message");
    const button = $("#create-schedule");
    if (!query) {
      msg.dataset.kind = "error";
      msg.textContent = "Enter a search query.";
      $("#schedule-query").focus();
      return;
    }
    button.disabled = true;
    msg.dataset.kind = "";
    msg.textContent = "POST /api/schedules · save with configured source provenance…";
    try {
      const result = await api("/schedules", {
        method: "POST",
        body: JSON.stringify({ query, profile, interval_seconds: intervalSeconds, enabled }),
      });
      const schedule = result.schedule || {};
      state.selectedSchedule = Number(schedule.id);
      msg.dataset.kind = "ok";
      msg.textContent = `Saved schedule #${schedule.id} · source ${schedule.source || "unknown"}${schedule.enabled ? " · enabled" : " · paused"}.`;
      $("#schedule-query").value = "";
      await loadSchedules();
      if (schedule.id) await selectSchedule(schedule.id);
    } catch (error) {
      msg.dataset.kind = "error";
      msg.textContent = endpointNote(error, "/api/schedules");
    } finally {
      button.disabled = false;
    }
  }

  function graphNode(id, kind, label, data, x, y) {
    return { id, kind, label, data, x, y };
  }

  function buildGraph(runId, videos, commentEvidence) {
    const nodes = [];
    const edges = [];
    const byId = new Map();
    const edgeKeys = new Set();
    const addNode = (node) => {
      if (byId.has(node.id)) return byId.get(node.id);
      byId.set(node.id, node);
      nodes.push(node);
      return node;
    };
    const addEdge = (source, target, type = "link") => {
      if (!byId.has(source) || !byId.has(target) || source === target) return;
      const key = `${source}|${target}|${type}`;
      if (edgeKeys.has(key)) return;
      edgeKeys.add(key);
      edges.push({ id: key, source, target, type });
    };
    const run = state.runs.find((row) => Number(row.id) === Number(runId)) || { id: runId };
    addNode(graphNode(`run:${runId}`, "run", `run #${runId}`, run, 110, 280));

    videos.forEach((video, index) => {
      const videoId = `video:${video.id}`;
      addNode(graphNode(videoId, "video", `video #${video.id}`, video, 350, 95 + (index % 8) * 62));
      addEdge(`run:${runId}`, videoId, "run-video");
      for (const evidenceId of Array.isArray(video.evidence_ids) ? video.evidence_ids : []) {
        const key = `evidence:${evidenceId}`;
        addNode(graphNode(key, "evidence", `evidence #${evidenceId}`, { id: evidenceId, object_type: "video", object_id: video.id, source_url: video.url }, 820, 95 + (nodes.filter((node) => node.kind === "evidence").length % 8) * 62));
        addEdge(videoId, key, "citation");
      }
      const comments = Array.isArray(video.comments) ? video.comments : [];
      comments.forEach((comment, cIndex) => {
        const commentId = `comment:${comment.id}`;
        addNode(graphNode(commentId, "comment", `comment #${comment.id}`, { ...comment, video_id: video.id }, 570, 82 + ((index * 2 + cIndex) % 9) * 51));
        addEdge(videoId, commentId, "video-comment");
        if (comment.parent_source_id) {
          const parent = comments.find((candidate) => String(candidate.source_id) === String(comment.parent_source_id));
          if (parent) addEdge(`comment:${parent.id}`, commentId, "parent");
        }
        for (const evidence of commentEvidence.get(Number(comment.id)) || []) {
          const key = `evidence:${evidence.id}`;
          addNode(graphNode(key, "evidence", `evidence #${evidence.id}`, evidence, 820, 95 + (nodes.filter((node) => node.kind === "evidence").length % 8) * 62));
          addEdge(commentId, key, "citation");
        }
      });
    });

    for (const finding of state.findings) {
      const findingEvidence = Array.isArray(finding.evidence) ? finding.evidence : [];
      const belongsToRun = Number(finding.run_id) === Number(runId)
        || (finding.run_id === null || finding.run_id === undefined)
          && findingEvidence.some((evidence) => Number(evidence.run_id) === Number(runId));
      if (!belongsToRun) continue;
      const id = `finding:${finding.id}`;
      addNode(graphNode(id, "finding", `finding #${finding.id}`, finding, 350, 470 + (nodes.filter((node) => node.kind === "finding").length % 5) * 38));
      if (Number(finding.run_id) === Number(runId)) addEdge(`run:${runId}`, id, "run-finding");
      for (const evidence of Array.isArray(finding.evidence) ? finding.evidence : []) {
        const evidenceId = `evidence:${evidence.id}`;
        addNode(graphNode(evidenceId, "evidence", `evidence #${evidence.id}`, evidence, 820, 95 + (nodes.filter((node) => node.kind === "evidence").length % 8) * 62));
        addEdge(id, evidenceId, "citation");
        const objectId = `${evidence.object_type}:${evidence.object_id}`;
        if (byId.has(objectId)) addEdge(evidenceId, objectId, "citation");
      }
    }

    // Evidence rows that cite a graph object are connected even if they came
    // from a finding rather than the results payload.
    for (const node of nodes.filter((entry) => entry.kind === "evidence")) {
      const object = node.data;
      const objectId = `${object.object_type}:${object.object_id}`;
      if (byId.has(objectId)) addEdge(objectId, node.id, "citation");
    }

    // Re-space each kind into its own lane, without wrapping nodes onto one
    // another on runs that exceed the first viewport's original small sample.
    for (const kind of ["video", "comment", "finding", "evidence"]) {
      const lane = nodes.filter((node) => node.kind === kind);
      lane.forEach((node, index) => {
        node.y = lane.length < 2 ? 280 : 48 + index * (464 / (lane.length - 1));
      });
    }

    // Keep the overview legible on unusually large runs; all data remains in
    // the record list. The cap is disclosed next to the graph.
    const cap = 120;
    const visibleNodes = nodes.slice(0, cap);
    const visibleIds = new Set(visibleNodes.map((node) => node.id));
    const visibleEdges = edges.filter((edge) => visibleIds.has(edge.source) && visibleIds.has(edge.target));
    return { nodes: visibleNodes, edges: visibleEdges, totalNodes: nodes.length, truncated: nodes.length > cap };
  }

  async function renderGraph(runId, videos, commentEvidence, error = null) {
    state.currentVideos = videos;
    state.currentEvidence = commentEvidence;
    if (error) {
      $("#graph-count").textContent = "unavailable";
      setBlock("#graph-empty", "Graph sources unavailable", endpointNote(error, `/api/jobs/${runId}/results`));
      return;
    }
    const graph = buildGraph(runId, videos, commentEvidence);
    const hideIsolated = $("#hide-isolated").checked;
    const degree = new Map();
    for (const edge of graph.edges) {
      degree.set(edge.source, (degree.get(edge.source) || 0) + 1);
      degree.set(edge.target, (degree.get(edge.target) || 0) + 1);
    }
    state.graphNodes = hideIsolated ? graph.nodes.filter((node) => degree.has(node.id)) : graph.nodes;
    const activeIds = new Set(state.graphNodes.map((node) => node.id));
    state.graphEdges = graph.edges.filter((edge) => activeIds.has(edge.source) && activeIds.has(edge.target));
    state.nodeById = new Map(state.graphNodes.map((node) => [node.id, node]));
    state.edgeById = new Map();
    const extra = graph.truncated ? ` · showing 120 of ${graph.totalNodes}; records below are not capped` : "";
    $("#graph-count").textContent = `${state.graphNodes.length} nodes · ${state.graphEdges.length} recorded links${extra}`;
    if (!state.graphNodes.length) {
      $("#graph-svg").hidden = true;
      $("#graph-tools").hidden = graph.nodes.length === 0;
      $("#node-panel").hidden = true;
      setBlock("#graph-empty", "No connected graph records", graph.nodes.length
        ? `All ${graph.nodes.length} returned graph nodes are isolated. Turn off “hide isolated nodes” to inspect them.`
        : `No video, comment or cited finding links were returned for run #${runId}.`);
      $("#graph-empty").style.pointerEvents = "auto";
      return;
    }
    $("#graph-empty").hidden = true;
    $("#graph-empty").style.pointerEvents = "none";
    $("#graph-svg").hidden = false;
    $("#graph-tools").hidden = false;
    $("#node-panel").hidden = true;
    drawGraph();
  }

  function drawGraph() {
    const edgesLayer = $("#graph-edges");
    const nodesLayer = $("#graph-nodes");
    edgesLayer.replaceChildren();
    nodesLayer.replaceChildren();
    const transform = `translate(${state.panX} ${state.panY}) scale(${state.zoom})`;
    $("#graph-world").setAttribute("transform", transform);
    const degree = new Map();
    for (const edge of state.graphEdges) {
      const source = state.nodeById.get(edge.source);
      const target = state.nodeById.get(edge.target);
      if (!source || !target) continue;
      degree.set(source.id, (degree.get(source.id) || 0) + 1);
      degree.set(target.id, (degree.get(target.id) || 0) + 1);
      const path = svgElement("path", {
        d: `M ${source.x} ${source.y} C ${source.x + (target.x - source.x) * 0.45} ${source.y}, ${source.x + (target.x - source.x) * 0.55} ${target.y}, ${target.x} ${target.y}`,
        class: "edge", "data-id": edge.id, "data-edge": edge.type,
      });
      edgesLayer.append(path);
      state.edgeById.set(edge.id, path);
    }
    for (const node of state.graphNodes) {
      const group = svgElement("g", {
        class: "node", "data-id": node.id, "data-kind": node.kind,
        transform: `translate(${node.x} ${node.y})`, role: "button", tabindex: "0",
        "aria-label": `${node.kind}: ${node.label}. Select to inspect details.`,
      });
      const radius = node.kind === "run" ? 9 : node.kind === "finding" ? 8 : node.kind === "video" ? 7 : 5;
      group.append(svgElement("circle", { r: radius }));
      const label = svgElement("text", { x: 13, y: 4 });
      label.textContent = node.label;
      group.append(label);
      group.addEventListener("pointerdown", onNodePointerDown);
      group.addEventListener("pointermove", onNodePointerMove);
      group.addEventListener("pointerup", onNodePointerUp);
      group.addEventListener("pointercancel", onNodePointerUp);
      group.addEventListener("click", () => { if (!state.dragged) selectGraphNode(node.id); });
      group.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          selectGraphNode(node.id);
        }
      });
      nodesLayer.append(group);
    }
    if (state.selectedNode) selectGraphNode(state.selectedNode);
  }

  function worldPoint(event) {
    const svg = $("#graph-svg");
    const point = svg.createSVGPoint();
    point.x = event.clientX;
    point.y = event.clientY;
    const svgPoint = point.matrixTransform(svg.getScreenCTM().inverse());
    return { x: (svgPoint.x - state.panX) / state.zoom, y: (svgPoint.y - state.panY) / state.zoom };
  }

  function onNodePointerDown(event) {
    if (event.button !== 0) return;
    const id = event.currentTarget.dataset.id;
    const node = state.nodeById.get(id);
    if (!node) return;
    const point = worldPoint(event);
    state.drag = { type: "node", id, pointerId: event.pointerId, startX: point.x, startY: point.y, nodeX: node.x, nodeY: node.y, moved: false };
    state.dragged = false;
    event.currentTarget.setPointerCapture(event.pointerId);
    event.preventDefault();
    event.stopPropagation();
  }

  function onNodePointerMove(event) {
    if (!state.drag || state.drag.pointerId !== event.pointerId || state.drag.type !== "node") return;
    const point = worldPoint(event);
    const dx = point.x - state.drag.startX;
    const dy = point.y - state.drag.startY;
    if (Math.abs(dx) + Math.abs(dy) > 4) state.drag.moved = state.dragged = true;
    const node = state.nodeById.get(state.drag.id);
    if (!node) return;
    node.x = state.drag.nodeX + dx;
    node.y = state.drag.nodeY + dy;
    const group = [...$("#graph-nodes").children].find((item) => item.dataset.id === node.id);
    if (group) group.setAttribute("transform", `translate(${node.x} ${node.y})`);
    drawEdgesOnly();
  }

  function onNodePointerUp(event) {
    if (!state.drag || state.drag.pointerId !== event.pointerId) return;
    const didMove = state.drag.moved;
    state.drag = null;
    if (didMove) window.setTimeout(() => { state.dragged = false; }, 0);
  }

  function drawEdgesOnly() {
    for (const edge of state.graphEdges) {
      const source = state.nodeById.get(edge.source);
      const target = state.nodeById.get(edge.target);
      const path = state.edgeById.get(edge.id);
      if (!source || !target || !path) continue;
      path.setAttribute("d", `M ${source.x} ${source.y} C ${source.x + (target.x - source.x) * 0.45} ${source.y}, ${source.x + (target.x - source.x) * 0.55} ${target.y}, ${target.x} ${target.y}`);
    }
  }

  function selectGraphNode(id) {
    const node = state.nodeById.get(id);
    if (!node) return;
    state.selectedNode = id;
    const adjacent = new Set([id]);
    for (const edge of state.graphEdges) if (edge.source === id || edge.target === id) { adjacent.add(edge.source); adjacent.add(edge.target); }
    for (const group of $("#graph-nodes").children) {
      const nodeId = group.dataset.id;
      group.classList.toggle("is-hot", adjacent.has(nodeId));
      group.classList.toggle("is-dim", !adjacent.has(nodeId));
      group.classList.toggle("is-selected", nodeId === id);
    }
    for (const edge of state.graphEdges) {
      const path = state.edgeById.get(edge.id);
      if (!path) continue;
      const hot = edge.source === id || edge.target === id;
      path.classList.toggle("is-hot", hot);
      path.classList.toggle("is-dim", !hot);
    }
    renderNodePanel(node);
  }

  function renderNodePanel(node) {
    const panel = $("#node-panel");
    panel.replaceChildren();
    const dl = element("dl");
    const add = (name, value, isLink = false) => {
      if (value === null || value === undefined || value === "") return;
      dl.append(element("dt", name));
      const dd = element("dd");
      if (isLink) dd.append(safeLink(String(value), String(value)));
      else dd.textContent = String(value);
      dl.append(dd);
    };
    add("record", node.label);
    add("type", node.kind);
    const data = node.data || {};
    if (node.kind === "run") {
      add("query", data.query);
      add("status", data.status);
      add("profile", data.profile);
      add("pages", data.pages_fetched);
    } else if (node.kind === "video") {
      add("author", data.author);
      add("description", data.description);
      add("source URL", data.url, true);
      add("evidence IDs", (data.evidence_ids || []).map((id) => `#${id}`).join(", "));
    } else if (node.kind === "comment") {
      add("author", data.author);
      add("text", data.text);
      add("parent source ID", data.parent_source_id);
      add("video record", data.video_id);
    } else if (node.kind === "finding") {
      add("claim type", data.claim_type);
      add("topic", data.topic);
      add("statement", data.statement);
      add("run", data.run_id);
    } else if (node.kind === "evidence") {
      add("object", `${data.object_type || "unknown"} #${data.object_id ?? "?"}`);
      add("source", data.source);
      add("quote", data.quote);
      add("locator", data.locator);
      add("captured", data.captured_at);
      add("source URL", data.source_url, true);
    }
    panel.append(dl);
    panel.hidden = false;
    const evidenceId = node.kind === "evidence" ? data.id : null;
    for (const focus of document.querySelectorAll("[data-evidence-focus]")) focus.removeAttribute("data-evidence-focus");
    if (evidenceId !== null) {
      const target = document.querySelector(`[data-evidence-focus="${CSS.escape(String(evidenceId))}"]`);
      if (target) target.dataset.evidenceFocus = String(evidenceId);
    }
  }

  function onGraphPointerDown(event) {
    if (event.target.closest(".node") || event.button !== 0) return;
    state.drag = { type: "pan", pointerId: event.pointerId, startX: event.clientX, startY: event.clientY, panX: state.panX, panY: state.panY };
    $("#graph-svg").setAttribute("data-grabbing", "true");
    $("#graph-svg").setPointerCapture(event.pointerId);
  }

  function onGraphPointerMove(event) {
    if (!state.drag || state.drag.pointerId !== event.pointerId || state.drag.type !== "pan") return;
    state.panX = state.drag.panX + event.clientX - state.drag.startX;
    state.panY = state.drag.panY + event.clientY - state.drag.startY;
    $("#graph-world").setAttribute("transform", `translate(${state.panX} ${state.panY}) scale(${state.zoom})`);
  }

  function onGraphPointerUp(event) {
    if (!state.drag || state.drag.pointerId !== event.pointerId || state.drag.type !== "pan") return;
    state.drag = null;
    $("#graph-svg").setAttribute("data-grabbing", "false");
  }

  function resetGraphView() {
    state.zoom = 1;
    state.panX = 0;
    state.panY = 0;
    drawGraph();
  }

  async function monitorJob(jobId) {
    const id = Number(jobId);
    if (state.monitoringJobs.has(id)) return;
    state.monitoringJobs.add(id);
    try {
      while (true) {
        await new Promise((resolve) => setTimeout(resolve, 1000));
        const report = await api(`/jobs/${id}`);
        if (state.selectedRun === id) renderTask(report);
        await loadRuns();
        if (report.job && report.job.terminal) {
          if (state.selectedRun === id) await selectRun(id);
          const msg = $("#form-message");
          msg.dataset.kind = report.job.status === "succeeded" ? "ok" : "error";
          msg.textContent = `Job #${id} finished: ${report.job.status}.`;
          return;
        }
      }
    } catch (error) {
      const msg = $("#form-message");
      msg.dataset.kind = "error";
      msg.textContent = endpointNote(error, `/api/jobs/${id}`);
    } finally {
      state.monitoringJobs.delete(id);
    }
  }

  async function submitJob(event) {
    event.preventDefault();
    const query = $("#query").value.trim();
    const profile = $("#profile").value;
    const msg = $("#form-message");
    const button = $("#submit-job");
    if (!query) {
      msg.dataset.kind = "error";
      msg.textContent = "Enter a search query.";
      $("#query").focus();
      return;
    }
    button.disabled = true;
    msg.dataset.kind = "";
    msg.textContent = "POST /api/jobs · enqueue using the configured source adapter…";
    try {
      const result = await api("/jobs", { method: "POST", body: JSON.stringify({ query, profile }) });
      const jobId = Number(result.job_id);
      msg.dataset.kind = "ok";
      msg.textContent = `Task queued: job #${jobId} · ${result.status || "queued"}.`;
      await Promise.all([loadRuns(), loadFindings(), loadHealth()]);
      if (jobId) {
        await selectRun(jobId);
        void monitorJob(jobId);
      }
      $("#query").value = "";
    } catch (error) {
      msg.dataset.kind = "error";
      msg.textContent = endpointNote(error, "/api/jobs");
    } finally {
      button.disabled = false;
    }
  }

  async function refreshAll() {
    await Promise.all([loadHealth(), loadRuns(), loadFindings(), loadSchedules()]);
    if (state.selectedRun !== null) {
      await selectRun(state.selectedRun);
      const selected = state.runs.find((run) => Number(run.id) === Number(state.selectedRun));
      if (selected && (selected.status === "queued" || selected.status === "running")) {
        void monitorJob(selected.id);
      }
    }
  }

  function init() {
    $("#refresh").addEventListener("click", refreshAll);
    $("#refresh-schedules").addEventListener("click", loadSchedules);
    $("#launch-form").addEventListener("submit", submitJob);
    $("#schedule-form").addEventListener("submit", submitSchedule);
    $("#hide-isolated").addEventListener("change", () => {
      if (state.selectedRun !== null) renderGraph(state.selectedRun, state.currentVideos || [], state.currentEvidence || new Map());
    });
    $("#graph-reset").addEventListener("click", resetGraphView);
    const svg = $("#graph-svg");
    svg.addEventListener("pointerdown", onGraphPointerDown);
    svg.addEventListener("pointermove", onGraphPointerMove);
    svg.addEventListener("pointerup", onGraphPointerUp);
    svg.addEventListener("pointercancel", onGraphPointerUp);
    svg.addEventListener("wheel", (event) => {
      event.preventDefault();
      const factor = event.deltaY < 0 ? 1.12 : 1 / 1.12;
      const point = svg.createSVGPoint();
      point.x = event.clientX;
      point.y = event.clientY;
      const position = point.matrixTransform(svg.getScreenCTM().inverse());
      state.panX = position.x - (position.x - state.panX) * factor;
      state.panY = position.y - (position.y - state.panY) * factor;
      state.zoom = Math.max(0.5, Math.min(2.5, state.zoom * factor));
      $("#graph-world").setAttribute("transform", `translate(${state.panX} ${state.panY}) scale(${state.zoom})`);
    }, { passive: false });
    refreshAll();
  }

  document.addEventListener("DOMContentLoaded", init, { once: true });
})();
