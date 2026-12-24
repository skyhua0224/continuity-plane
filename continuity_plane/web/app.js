"use strict";

// Show client errors on the page instead of leaving it blank.
(function () {
  function show(message) {
    let box = document.getElementById("client-error");
    if (!box) {
      box = document.createElement("div");
      box.id = "client-error";
      box.setAttribute("role", "alert");
      box.style.cssText = "position:fixed;left:8px;right:8px;bottom:8px;z-index:100;padding:10px 12px;border-radius:8px;background:#7f1d1d;color:#fff;font:13px/1.4 system-ui,sans-serif;white-space:pre-wrap;overflow-wrap:anywhere;max-height:40vh;overflow:auto";
      (document.body || document.documentElement).appendChild(box);
    }
    box.textContent = "Board error: " + message + "\n" + navigator.userAgent;
  }
  if (typeof window.addEventListener !== "function") return;
  window.addEventListener("error", (event) => {
    show((event.message || "script error") + (event.filename ? " @ " + event.filename + ":" + event.lineno : ""));
  });
  window.addEventListener("unhandledrejection", (event) => {
    const reason = event.reason;
    show(reason && reason.stack ? String(reason.stack).split("\n").slice(0, 3).join("\n") : String(reason));
  });
})();

(function () {
  const STALE_IDLE_SECONDS = 300;
  const POLL_INTERVAL_MS = 3000;
  const MAX_FEED_ITEMS = 300;

  const state = {
    projects: [],
    projectId: null,
    taskId: null,
    jobId: null,
    jobData: null,
    jobSig: "",
    jobTimer: null,
    openState: new Map(),
    rosterHtml: "",
    overview: null,
    jobs: [],
    jobsLoadedAt: 0,
    cards: [],
    selectedCardIndex: -1,
    events: [],
    eventCursor: 0,
    seenCursors: new Set(),
    observedKinds: new Set(["board.post"]),
    follow: true,
    showRecentJobs: false,
    cardStatus: "open",
    cardMilestone: "",
    cardQuery: "",
    feedKind: "",
    feedCard: "",
    feedModel: "",
    sse: null,
    pollTimer: null,
    sseRetryTimer: null,
    refreshTimer: null,
    tickTimer: null,
  };

  // --- Escaping & safe Markdown subset renderer ---

  function escapeHtml(text) {
    return String(text == null ? "" : text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function renderInlineMarkdown(rawLine) {
    // Split on inline code spans first so code content is never formatted.
    const parts = String(rawLine).split(/(`[^`]+`)/g);
    return parts
      .map((part) => {
        if (part.length >= 2 && part.startsWith("`") && part.endsWith("`")) {
          return "<code>" + escapeHtml(part.slice(1, -1)) + "</code>";
        }
        let html = escapeHtml(part);
        // Safe links: only http:// or https:// become anchors with rel=noopener noreferrer.
        html = html.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_m, label, url) => {
          const decodedUrl = url.replace(/&amp;/g, "&");
          if (/^https?:\/\//i.test(decodedUrl)) {
            return (
              '<a href="' +
              escapeHtml(decodedUrl) +
              '" target="_blank" rel="noopener noreferrer">' +
              label +
              "</a>"
            );
          }
          return label + " (" + url + ")";
        });
        html = html.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
        html = html.replace(/(^|[^*])\*([^*]+)\*(?!\*)/g, "$1<em>$2</em>");
        return html;
      })
      .join("");
  }

  function renderMarkdownSafe(source) {
    const text = String(source == null ? "" : source).replace(/\r\n?/g, "\n");
    if (!text.trim()) {
      return '<div class="empty-state">None</div>';
    }
    const lines = text.split("\n");
    const out = [];
    let inCode = false;
    let codeLines = [];
    let listType = null; // "ul" | "ol" | null
    let paragraph = [];

    function flushParagraph() {
      if (paragraph.length) {
        out.push("<p>" + paragraph.map(renderInlineMarkdown).join("<br>") + "</p>");
        paragraph = [];
      }
    }

    function flushList() {
      if (listType) {
        out.push("</" + listType + ">");
        listType = null;
      }
    }

    for (let i = 0; i < lines.length; i += 1) {
      const line = lines[i];
      if (line.trim().startsWith("```")) {
        flushParagraph();
        flushList();
        if (!inCode) {
          inCode = true;
          codeLines = [];
        } else {
          out.push("<pre><code>" + escapeHtml(codeLines.join("\n")) + "</code></pre>");
          inCode = false;
          codeLines = [];
        }
        continue;
      }
      if (inCode) {
        codeLines.push(line);
        continue;
      }
      if (!line.trim()) {
        flushParagraph();
        flushList();
        continue;
      }
      const heading = line.match(/^(#{1,6})\s+(.*)$/);
      if (heading) {
        flushParagraph();
        flushList();
        const level = heading[1].length;
        out.push("<h" + level + ">" + renderInlineMarkdown(heading[2]) + "</h" + level + ">");
        continue;
      }
      if (/^([-*_])\1{2,}\s*$/.test(line.trim())) {
        flushParagraph();
        flushList();
        out.push("<hr>");
        continue;
      }
      const quote = line.match(/^>\s?(.*)$/);
      if (quote) {
        flushParagraph();
        flushList();
        out.push("<blockquote>" + renderInlineMarkdown(quote[1]) + "</blockquote>");
        continue;
      }
      const ul = line.match(/^\s*[-*+]\s+(.*)$/);
      if (ul) {
        flushParagraph();
        if (listType !== "ul") {
          flushList();
          out.push("<ul>");
          listType = "ul";
        }
        out.push("<li>" + renderInlineMarkdown(ul[1]) + "</li>");
        continue;
      }
      const ol = line.match(/^\s*\d+\.\s+(.*)$/);
      if (ol) {
        flushParagraph();
        if (listType !== "ol") {
          flushList();
          out.push("<ol>");
          listType = "ol";
        }
        out.push("<li>" + renderInlineMarkdown(ol[1]) + "</li>");
        continue;
      }
      flushList();
      paragraph.push(line);
    }

    if (inCode) {
      out.push("<pre><code>" + escapeHtml(codeLines.join("\n")) + "</code></pre>");
    }
    flushParagraph();
    flushList();
    return out.join("\n");
  }

  // Expose safe helpers for automated smoke checks.
  window.__continuityBoard = {
    escapeHtml,
    renderMarkdownSafe,
    parseRoute,
    renderTimeline: timelineHtml,
    renderJobHeader: jobHeaderHtml,
  };

  // --- Routing ---

  function parseRoute(hashValue) {
    const raw = String(hashValue || "").replace(/^#/, "");
    const parts = raw.split("/").filter(Boolean).map((p) => {
      try {
        return decodeURIComponent(p);
      } catch (_e) {
        return p;
      }
    });
    if (parts[0] === "projects" && parts[1]) {
      if (parts[2] === "cards" && parts[3]) {
        return { projectId: parts[1], taskId: parts[3] };
      }
      if (parts[2] === "jobs" && parts[3]) {
        return { projectId: parts[1], taskId: null, jobId: parts[3] };
      }
      return { projectId: parts[1], taskId: null };
    }
    return { projectId: null, taskId: null };
  }

  function projectHash(projectId) {
    return "#/projects/" + encodeURIComponent(projectId);
  }

  function cardHash(projectId, taskId) {
    return "#/projects/" + encodeURIComponent(projectId) + "/cards/" + encodeURIComponent(taskId);
  }

  function jobHash(projectId, jobId) {
    return "#/projects/" + encodeURIComponent(projectId) + "/jobs/" + encodeURIComponent(jobId);
  }

  // --- Formatting helpers ---

  function statusBadgeClass(status) {
    const s = String(status || "").toLowerCase();
    if (s === "completed" || s === "merged" || s === "alive" || s === "done" || s === "achieved") {
      return "badge-ok";
    }
    if (s === "active" || s === "running" || s === "dispatched") {
      return "badge-info";
    }
    if (s === "ready-for-review" || s === "queued" || s === "blocked" || s === "remote" || s === "waiting") {
      return "badge-warn";
    }
    if (s === "failed" || s === "interrupted" || s === "lost" || s === "gone" || s === "rejected") {
      return "badge-danger";
    }
    return "badge-muted";
  }

  function shortTime(iso) {
    if (!iso) return "";
    const s = String(iso);
    return s.length >= 19 ? s.slice(0, 19).replace("T", " ") : s;
  }

  function formatDuration(seconds) {
    if (seconds == null || Number.isNaN(seconds)) return "—";
    const s = Math.max(0, Math.floor(seconds));
    if (s < 60) return s + "s";
    const m = Math.floor(s / 60);
    if (m < 60) return m + "m " + (s % 60) + "s";
    const h = Math.floor(m / 60);
    return h + "h " + (m % 60) + "m";
  }

  function isJobActive(job) {
    return job && (job.status === "running" || job.status === "dispatched");
  }

  function effectiveIdleSeconds(job) {
    const live = job && job.liveness;
    if (!live || live.idle_seconds == null) return null;
    const elapsed = state.jobsLoadedAt ? Math.max(0, Math.floor((Date.now() - state.jobsLoadedAt) / 1000)) : 0;
    return isJobActive(job) ? live.idle_seconds + elapsed : live.idle_seconds;
  }

  function isJobStale(job) {
    if (!isJobActive(job)) return false;
    const live = job.liveness || {};
    if (live.runner === "gone" || live.worker === "gone") return true;
    if (live.waiting === "auto-resume" || job.auto_resume_waiting) return false;
    const idle = effectiveIdleSeconds(job);
    return idle != null && idle >= STALE_IDLE_SECONDS;
  }

  // --- API ---

  async function apiGet(url) {
    const resp = await fetch(url, {
      method: "GET",
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    });
    if (resp.status === 401) {
      setConnStatus("offline", "Auth required");
      throw new Error("Authentication required");
    }
    if (!resp.ok) {
      throw new Error("HTTP " + resp.status);
    }
    return resp.json();
  }

  function setConnStatus(mode, label) {
    const el = document.getElementById("conn-status");
    if (!el) return;
    el.className = "status-pill status-" + mode;
    el.textContent = label;
  }

  // --- Theme ---

  function initTheme() {
    try {
      const saved = localStorage.getItem("continuity-web-theme");
      if (saved === "light" || saved === "dark") {
        document.documentElement.setAttribute("data-theme", saved);
      }
    } catch (_e) {
      // Ignore storage errors.
    }
  }

  function toggleTheme() {
    const current = document.documentElement.getAttribute("data-theme");
    const prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
    const next = current ? (current === "dark" ? "light" : "dark") : prefersDark ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    try {
      localStorage.setItem("continuity-web-theme", next);
    } catch (_e) {
      // Ignore storage errors.
    }
  }

  // --- Rendering ---

  function renderProjects() {
    const list = document.getElementById("projects-list");
    const count = document.getElementById("projects-count");
    count.textContent = String(state.projects.length);
    if (!state.projects.length) {
      list.innerHTML = '<div class="empty-state">No registered projects found.</div>';
      return;
    }
    list.innerHTML = state.projects
      .map((p) => {
        const active = p.project_id === state.projectId ? " active" : "";
        return (
          '<a class="project-item' +
          active +
          '" href="' +
          projectHash(p.project_id) +
          '">' +
          '<div class="project-item-name">' +
          escapeHtml(p.project_id) +
          "</div>" +
          '<div class="project-item-meta">' +
          '<span class="badge badge-muted">' +
          escapeHtml(p.open_count) +
          " open</span>" +
          (p.running_count > 0
            ? '<span class="badge badge-info">' + escapeHtml(p.running_count) + " running</span>"
            : "") +
          (p.review_count > 0
            ? '<span class="badge badge-warn">' + escapeHtml(p.review_count) + " review</span>"
            : "") +
          "</div></a>"
        );
      })
      .join("");
  }

  function renderOverview() {
    const ov = state.overview;
    if (!ov) return;
    document.getElementById("project-title").textContent = ov.project_id;
    const consoleLink = document.getElementById("console-link");
    if (consoleLink) consoleLink.href = "/console/#/projects/" + encodeURIComponent(ov.project_id) + "/overview";
    const crumb = document.getElementById("active-project-crumb");
    crumb.hidden = false;
    crumb.textContent = state.taskId ? ov.project_id + " / " + state.taskId : ov.project_id;

    const goal = ov.goal;
    const goalTitle = document.getElementById("goal-title");
    const goalDesc = document.getElementById("goal-description");
    const goalCriteria = document.getElementById("goal-criteria");
    if (goal && goal.title) {
      goalTitle.textContent = goal.title + (goal.status ? " [" + goal.status + "]" : "");
      if (goal.description) {
        goalDesc.hidden = false;
        goalDesc.textContent = goal.description;
      } else {
        goalDesc.hidden = true;
      }
      if (Array.isArray(goal.success_criteria) && goal.success_criteria.length) {
        goalCriteria.hidden = false;
        goalCriteria.innerHTML = goal.success_criteria
          .map((item) => "<li>" + escapeHtml(item) + "</li>")
          .join("");
      } else {
        goalCriteria.hidden = true;
      }
    } else {
      goalTitle.textContent = "No project goal set";
      goalDesc.hidden = true;
      goalCriteria.hidden = true;
    }

    const counts = ov.counts || {};
    const pills = [
      ["open", "Open", counts.open || 0],
      ["review", "Review", counts.review || 0],
      ["queued", "Queued", counts.queued || 0],
      ["blocked", "Blocked", counts.blocked || 0],
      ["all", "All", counts.all || 0],
    ];
    const bar = document.getElementById("status-counts");
    bar.innerHTML =
      pills
        .map(
          ([key, label, n]) =>
            '<button class="count-pill-btn" type="button" data-status-jump="' +
            escapeHtml(key) +
            '">' +
            escapeHtml(label) +
            " <strong>" +
            escapeHtml(n) +
            "</strong></button>"
        )
        .join("") +
      (counts.archived
        ? '<span class="count-chip">Archived ' + escapeHtml(counts.archived) + "</span>"
        : "");

    const milestones = ov.milestones || [];
    const msWrap = document.getElementById("milestones-wrap");
    const msList = document.getElementById("milestones-list");
    const msSelect = document.getElementById("card-milestone-filter");
    const currentMs = state.cardMilestone;
    msSelect.innerHTML =
      '<option value="">All milestones</option>' +
      milestones
        .map(
          (m) =>
            '<option value="' +
            escapeHtml(m.milestone_id) +
            '">' +
            escapeHtml(m.milestone_id + " — " + m.title) +
            "</option>"
        )
        .join("");
    msSelect.value = currentMs;

    if (!milestones.length) {
      msWrap.hidden = true;
      return;
    }
    msWrap.hidden = false;
    msList.innerHTML = milestones
      .map((m) => {
        const c = m.counts || { done: 0, in_progress: 0, queued: 0 };
        const total = m.total || c.done + c.in_progress + c.queued;
        const pctDone = total ? Math.round((c.done / total) * 100) : 0;
        const pctAct = total ? Math.round((c.in_progress / total) * 100) : 0;
        const pctQ = total ? Math.max(0, 100 - pctDone - pctAct) : 0;
        return (
          '<div class="milestone-card">' +
          '<div class="milestone-head"><span>' +
          escapeHtml(m.title) +
          '</span><span class="badge ' +
          statusBadgeClass(m.status) +
          '">' +
          escapeHtml(pctDone) +
          "%</span></div>" +
          '<div class="progress-track" aria-label="Milestone progress">' +
          '<div class="progress-done" style="width:' +
          pctDone +
          '%"></div>' +
          '<div class="progress-active" style="width:' +
          pctAct +
          '%"></div>' +
          '<div class="progress-queued" style="width:' +
          pctQ +
          '%"></div>' +
          "</div>" +
          '<div class="milestone-meta"><span>' +
          escapeHtml(m.milestone_id) +
          "</span><span>" +
          escapeHtml(c.done) +
          " done · " +
          escapeHtml(c.in_progress) +
          " active · " +
          escapeHtml(c.queued) +
          " queued</span></div></div>"
        );
      })
      .join("");
  }

  function formatCount(n) {
    if (n == null || Number.isNaN(Number(n))) return "—";
    const v = Number(n);
    if (v < 1000) return String(Math.round(v));
    if (v < 10000) return (v / 1000).toFixed(1) + "k";
    if (v < 1000000) return Math.round(v / 1000) + "k";
    return (v / 1000000).toFixed(v < 10000000 ? 2 : 1) + "M";
  }

  function formatPercent(ratio) {
    if (ratio == null || Number.isNaN(Number(ratio))) return "—";
    const pct = Math.round(Number(ratio) * 1000) / 10;
    return (Number.isInteger(pct) ? String(pct) : pct.toFixed(1)) + "%";
  }

  function formatMs(ms) {
    if (ms == null || Number.isNaN(Number(ms))) return "—";
    const v = Number(ms);
    if (v < 1000) return Math.round(v) + "ms";
    if (v < 10000) return (v / 1000).toFixed(1) + "s";
    return formatDuration(v / 1000);
  }

  function safeClass(value) {
    return String(value == null ? "" : value)
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "");
  }

  function warningCount(behaviour) {
    if (!behaviour) return 0;
    const n = Number(behaviour.total);
    return Number.isFinite(n) ? n : Array.isArray(behaviour.warnings) ? behaviour.warnings.length : 0;
  }

  function behaviourTitle(behaviour) {
    const items = (behaviour && behaviour.warnings) || [];
    return items.map((w) => (w.check_id ? w.check_id + ": " : "") + (w.message || "")).join("\n");
  }

  function usageCell(j) {
    const u = j.usage;
    if (!u) {
      return (
        '<div class="roster-usage roster-usage-empty">' +
        (isJobActive(j) ? "Usage: waiting for output" : "Usage not recorded") +
        "</div>"
      );
    }
    const parts = [];
    if (u.usage_reported && u.total_tokens != null) {
      parts.push(
        '<span title="Input + output tokens"><strong>' + escapeHtml(formatCount(u.total_tokens)) + "</strong> tokens</span>"
      );
      if (u.cache_hit_ratio != null) {
        parts.push(
          '<span title="Share of input tokens read from the cache">' +
            escapeHtml(formatPercent(u.cache_hit_ratio)) +
            " cached</span>"
        );
      }
    } else {
      parts.push('<span title="The provider reported no token counts">tokens n/a</span>');
    }
    if (u.turns != null) {
      parts.push("<span>" + escapeHtml(u.turns) + (u.turns === 1 ? " turn" : " turns") + "</span>");
    }
    if (u.tool_calls != null) {
      parts.push(
        '<span title="Tool calls (failed)">' +
          escapeHtml(u.tool_calls) +
          " tools" +
          (u.tool_calls_failed ? ' <span class="usage-failed">' + escapeHtml(u.tool_calls_failed) + " failed</span>" : "") +
          "</span>"
      );
    }
    return (
      '<div class="roster-usage" title="' +
      (u.live ? "Read from the job output so far" : "Usage recorded at job end") +
      '">' +
      parts.join("") +
      (u.live ? '<span class="usage-live">live</span>' : "") +
      "</div>"
    );
  }

  function rosterCardHtml(j) {
    const stale = isJobStale(j);
    const live = j.liveness || {};
    const idle = effectiveIdleSeconds(j);
    const procState = live.worker && live.worker !== "unknown" ? live.worker : live.runner || "unknown";
    const waitInfo = j.auto_resume_waiting
      ? "auto-resume" + (j.auto_resume_waiting.reason ? " (" + j.auto_resume_waiting.reason + ")" : "")
      : live.waiting || "";
    const cardLink =
      j.task_id && state.projectId
        ? '<a class="mono" href="' + cardHash(state.projectId, j.task_id) + '">' + escapeHtml(j.task_id) + "</a>"
        : '<span class="mono">' + escapeHtml(j.task_id || j.job_id || "—") + "</span>";
    const warnings = warningCount(j.behaviour);
    const jobLink =
      j.job_id && state.projectId
        ? '<a class="roster-link" href="' +
          jobHash(state.projectId, j.job_id) +
          '" aria-label="Open the timeline of job ' +
          escapeHtml(j.job_id) +
          '">Timeline</a>'
        : "";
    return (
      '<article class="roster-card' +
      (stale ? " stale" : "") +
      '">' +
      '<div class="roster-top">' +
      cardLink +
      "<div>" +
      (stale ? '<span class="badge badge-danger">stale</span> ' : "") +
      '<span class="badge ' +
      statusBadgeClass(j.status) +
      '">' +
      escapeHtml(j.status) +
      "</span></div></div>" +
      (j.title ? '<div class="card-title-line">' + escapeHtml(j.title) + "</div>" : "") +
      '<div class="roster-meta">' +
      "<span>Model: <strong>" +
      escapeHtml(j.model || "—") +
      "</strong></span>" +
      (j.channel ? "<span>Channel: " + escapeHtml(j.channel) + "</span>" : "") +
      (isJobActive(j)
        ? '<span class="badge ' + statusBadgeClass(procState) + '">' + escapeHtml(procState) + "</span>"
        : "") +
      (idle != null
        ? '<span title="Time since last output" data-silent-job="' + escapeHtml(j.job_id || "") + '"></span>'
        : "") +
      (waitInfo ? '<span class="badge badge-warn">' + escapeHtml(waitInfo) + "</span>" : "") +
      "</div>" +
      usageCell(j) +
      '<div class="roster-foot">' +
      (warnings > 0
        ? '<a class="badge badge-warn roster-warn" href="' +
          (j.job_id && state.projectId ? jobHash(state.projectId, j.job_id) : "#") +
          '" title="' +
          escapeHtml(behaviourTitle(j.behaviour)) +
          '">' +
          escapeHtml(warnings) +
          (warnings === 1 ? " behaviour warning" : " behaviour warnings") +
          "</a>"
        : "<span></span>") +
      jobLink +
      "</div>" +
      (j.error_excerpt ? '<div class="roster-error">' + escapeHtml(j.error_excerpt) + "</div>" : "") +
      "</article>"
    );
  }

  function patchSilence(container) {
    container.querySelectorAll("[data-silent-job]").forEach((el) => {
      const job = state.jobs.find((j) => j.job_id === el.getAttribute("data-silent-job"));
      const idle = job ? effectiveIdleSeconds(job) : null;
      const text = idle != null ? "Silent " + formatDuration(idle) : "";
      if (el.textContent !== text) el.textContent = text;
    });
  }

  function renderRoster() {
    const container = document.getElementById("roster-list");
    const runBadge = document.getElementById("roster-running-badge");
    const staleBadge = document.getElementById("roster-stale-badge");
    const activeJobs = state.jobs.filter(isJobActive);
    const staleCount = activeJobs.filter(isJobStale).length;
    runBadge.textContent = activeJobs.length + " running";
    if (staleCount > 0) {
      staleBadge.hidden = false;
      staleBadge.textContent = staleCount + " stale";
    } else {
      staleBadge.hidden = true;
    }

    const shown = state.showRecentJobs ? state.jobs : activeJobs;
    // The silent time ticks every second: it is patched in place, so the
    // roster is replaced (and focus lost) only when something else changed.
    const html = shown.length
      ? shown.map(rosterCardHtml).join("")
      : '<div class="empty-state">' +
        (state.showRecentJobs ? "No recorded jobs in this project." : "No active workers right now.") +
        "</div>";
    if (html !== state.rosterHtml) {
      const focused = document.activeElement;
      const focusHref =
        focused && container.contains(focused) && focused.getAttribute ? focused.getAttribute("href") : null;
      container.innerHTML = html;
      state.rosterHtml = html;
      if (focusHref) {
        const again = Array.from(container.querySelectorAll("a[href]")).find((a) => a.getAttribute("href") === focusHref);
        if (again) again.focus({ preventScroll: true });
      }
    }
    patchSilence(container);
  }

  function renderCards() {
    const tbody = document.getElementById("cards-tbody");
    const totalEl = document.getElementById("cards-total");
    totalEl.textContent = String(state.cards.length);
    if (!state.cards.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="empty-state">No matching cards.</td></tr>';
      return;
    }
    tbody.innerHTML = state.cards
      .map((c, idx) => {
        const isSel = c.task_id === state.taskId || idx === state.selectedCardIndex;
        return (
          '<tr data-task-id="' +
          escapeHtml(c.task_id) +
          '" data-index="' +
          idx +
          '" class="' +
          (isSel ? "selected" : "") +
          '">' +
          '<td class="card-title-cell">' +
          '<div class="card-title-line">' +
          escapeHtml(c.title || c.task_id) +
          "</div>" +
          '<div class="card-id-sub">' +
          escapeHtml(c.task_id) +
          (c.milestone_id ? " · " + escapeHtml(c.milestone_id) : "") +
          (c.writing_warning_count > 0
            ? ' <span class="badge badge-warn" title="Report writing quality warnings">writing: ' +
              escapeHtml(c.writing_warning_count) +
              "</span>"
            : "") +
          "</div></td>" +
          '<td><span class="badge ' +
          statusBadgeClass(c.status) +
          '">' +
          escapeHtml(c.status) +
          "</span>" +
          (c.verdict
            ? ' <span class="badge ' +
              (c.verdict === "accept"
                ? "badge-ok"
                : c.verdict === "reject"
                  ? "badge-danger"
                  : "badge-warn") +
              '">' +
              escapeHtml(c.verdict) +
              "</span>"
            : "") +
          "</td>" +
          '<td class="mono">' +
          escapeHtml(c.assignee || "—") +
          "</td>" +
          '<td class="mono">' +
          escapeHtml(c.priority || "—") +
          "</td>" +
          '<td class="mono">' +
          escapeHtml(shortTime(c.updated_at).slice(5, 16)) +
          "</td></tr>"
        );
      })
      .join("");
  }

  function syncKindFilterOptions() {
    const select = document.getElementById("feed-kind-filter");
    const current = state.feedKind;
    const presets = ["", "board.post", "attempt.*", "task.*", "dispatch.*", "controller.*"];
    const extras = Array.from(state.observedKinds)
      .filter((k) => !presets.includes(k))
      .sort();
    const opts = [
      { value: "", label: "All event kinds" },
      { value: "board.post", label: "board.post" },
      { value: "attempt.*", label: "attempt.*" },
      { value: "task.*", label: "task.*" },
      { value: "dispatch.*", label: "dispatch.*" },
      { value: "controller.*", label: "controller.*" },
      ...extras.map((k) => ({ value: k, label: k })),
    ];
    select.innerHTML = opts
      .map((o) => '<option value="' + escapeHtml(o.value) + '">' + escapeHtml(o.label) + "</option>")
      .join("");
    select.value = current;
  }

  function eventMatchesFilters(ev) {
    if (state.feedKind) {
      const needle = state.feedKind.toLowerCase();
      const name = String(ev.event || "").toLowerCase();
      if (needle.endsWith("*")) {
        if (!name.startsWith(needle.slice(0, -1))) return false;
      } else if (name !== needle && !name.includes(needle)) {
        return false;
      }
    }
    if (state.feedCard) {
      const needle = state.feedCard.toLowerCase();
      if (!String(ev.task_id || "").toLowerCase().includes(needle)) return false;
    }
    if (state.feedModel) {
      const needle = state.feedModel.toLowerCase();
      const hay = [ev.model, ev.actor, ev.assignee, ev.author].filter(Boolean).join(" ").toLowerCase();
      if (!hay.includes(needle)) return false;
    }
    return true;
  }

  function renderFeed() {
    const list = document.getElementById("feed-list");
    document.getElementById("feed-cursor").textContent = "#" + state.eventCursor;
    const filtered = state.events.filter(eventMatchesFilters);
    if (!filtered.length) {
      list.innerHTML = '<div class="empty-state">No matching events yet.</div>';
      return;
    }
    list.innerHTML = filtered
      .map((ev) => {
        const isPost = ev.event === "board.post";
        const actor = ev.author || ev.actor || ev.assignee || "";
        const bodyText =
          ev.body || ev.text || ev.summary || ev.note || ev.message || ev.error_excerpt || ev.reason || "";
        const taskPart =
          ev.task_id && state.projectId
            ? '<a class="mono" href="' + cardHash(state.projectId, ev.task_id) + '">' + escapeHtml(ev.task_id) + "</a>"
            : "";
        return (
          '<article class="feed-item' +
          (isPost ? " board-post" : "") +
          '">' +
          '<div class="feed-item-head">' +
          '<span class="mono">#' +
          escapeHtml(ev.cursor) +
          "</span>" +
          '<span class="badge ' +
          (isPost ? "badge-info" : statusBadgeClass(ev.status || ev.event)) +
          '">' +
          escapeHtml(ev.event) +
          "</span>" +
          taskPart +
          (ev.model ? '<span class="badge badge-muted">' + escapeHtml(ev.model) + "</span>" : "") +
          (actor ? '<span class="mono">' + escapeHtml(actor) + "</span>" : "") +
          (ev.topic ? '<span class="badge badge-muted">' + escapeHtml(ev.topic) + "</span>" : "") +
          '<span class="feed-time">' +
          escapeHtml(shortTime(ev.observed_at).slice(11, 19)) +
          "</span></div>" +
          (bodyText ? '<div class="feed-body">' + escapeHtml(bodyText) + "</div>" : "") +
          "</article>"
        );
      })
      .join("");
    if (state.follow) {
      list.scrollTop = list.scrollHeight;
    }
  }

  function projectIdOf(card) {
    return (card && card.project_id) || state.projectId;
  }

  function renderCardDetail(card) {
    const pane = document.getElementById("detail-pane");
    pane.hidden = false;
    document.getElementById("detail-task-id").textContent = card.task_id;
    const statusEl = document.getElementById("detail-status");
    statusEl.textContent = card.status;
    statusEl.className = "badge " + statusBadgeClass(card.status);
    const priEl = document.getElementById("detail-priority");
    priEl.textContent = card.priority || "—";
    document.getElementById("detail-title").textContent = card.title || card.task_id;

    const ver = card.verification || {};
    const gaps = Array.isArray(ver.gaps) ? ver.gaps : [];
    const amendments = Array.isArray(card.amendments) ? card.amendments : [];
    const writingWarnings = Array.isArray(card.writing_warnings) ? card.writing_warnings : [];
    const jobs = Array.isArray(card.jobs) ? card.jobs : [];
    const deps = Array.isArray(card.dependencies) ? card.dependencies : [];

    const metaRows = [
      ["Assignee", card.assignee || "—"],
      ["Mode", card.mode || "—"],
      ["Milestone", card.milestone_id || "—"],
      ["Branch", card.branch || "—"],
      ["Worktree", card.worktree || "—"],
      ["Commit", card.commit || "—"],
      ["Updated", shortTime(card.updated_at) || "—"],
      ["Dependencies", deps.length ? deps.join(", ") : "None"],
    ];

    const parts = [];
    parts.push(
      '<div class="meta-grid">' +
        metaRows
          .map(
            ([label, val]) =>
              '<div><div class="meta-label">' +
              escapeHtml(label) +
              '</div><div class="meta-val mono">' +
              escapeHtml(val) +
              "</div></div>"
          )
          .join("") +
        "</div>"
    );

    const rev = card.review || null;
    const revLabel = rev && (rev.verdict || rev.state || rev.status);
    const revClass = rev && rev.stale
      ? "badge-warn"
      : revLabel === "accept"
        ? "badge-ok"
        : revLabel === "reject"
          ? "badge-danger"
          : revLabel === "changes-needed"
            ? "badge-warn"
            : "badge-info";
    const findings = (rev && Array.isArray(rev.findings)) ? rev.findings : [];
    const notVerified = (rev && Array.isArray(rev.not_verified)) ? rev.not_verified : [];
    parts.push(
      '<section class="detail-section"><h3>Verification &amp; Evidence</h3>' +
        '<div><span class="badge ' +
        (gaps.length ? "badge-warn" : "badge-ok") +
        '">' +
        escapeHtml(ver.stamp || (gaps.length ? "Gaps present" : "No verification gaps")) +
        "</span>" +
        (revLabel
          ? ' <span class="badge ' +
            revClass +
            '">Review: ' +
            escapeHtml(revLabel + (rev && rev.stale ? " (stale)" : "")) +
            "</span>"
          : "") +
        "</div>" +
        (findings.length
          ? '<ul class="gaps-list">' +
            findings
              .map(
                (f) =>
                  "<li><strong>[" +
                  escapeHtml(f.severity || "info") +
                  "]</strong> " +
                  escapeHtml((f.file || "") + (f.line ? ":" + f.line : "")) +
                  " — " +
                  escapeHtml(f.summary || "") +
                  "</li>"
              )
              .join("") +
            "</ul>"
          : "") +
        (notVerified.length
          ? '<div class="muted">Not verified: ' +
            escapeHtml(notVerified.join("; ")) +
            "</div>"
          : "") +
        (gaps.length
          ? '<ul class="gaps-list">' + gaps.map((g) => "<li>" + escapeHtml(g) + "</li>").join("") + "</ul>"
          : "") +
        "</section>"
    );

    if (amendments.length) {
      parts.push(
        '<section class="detail-section"><h3>Amendments (' +
          amendments.length +
          ")</h3>" +
          amendments
            .map(
              (a) =>
                '<div class="amendment-item"><div class="amendment-meta"><span>#' +
                escapeHtml(a.n) +
                " · " +
                escapeHtml(a.actor || "controller") +
                "</span><span>" +
                escapeHtml(a.delivered_at ? "delivered" : "pending") +
                "</span></div><div>" +
                escapeHtml(a.text) +
                "</div></div>"
            )
            .join("") +
          "</section>"
      );
    }

    if (writingWarnings.length) {
      parts.push(
        '<section class="detail-section"><h3>Writing Quality Warnings (' +
          writingWarnings.length +
          ')</h3><ul class="gaps-list">' +
          writingWarnings
            .map(
              (w) =>
                "<li><span class=\"mono\">[" +
                escapeHtml(w.code) +
                "] " +
                escapeHtml(w.location || "document") +
                "</span>: " +
                escapeHtml(w.suggestion) +
                (w.match ? ' (<span class="mono">' + escapeHtml(w.match) + "</span>)" : "") +
                "</li>"
            )
            .join("") +
          "</ul></section>"
      );
    }

    parts.push(
      '<section class="detail-section"><h3>Report' +
        (card.report_truncated ? " (truncated)" : "") +
        '</h3><div class="markdown-body">' +
        renderMarkdownSafe(card.report_text) +
        "</div></section>"
    );

    parts.push(
      '<section class="detail-section"><h3>Card Body' +
        (card.body_truncated ? " (truncated)" : "") +
        '</h3><div class="markdown-body">' +
        renderMarkdownSafe(card.body) +
        "</div></section>"
    );

    if (jobs.length) {
      parts.push(
        '<section class="detail-section"><h3>Recent Jobs</h3>' +
          jobs
            .map(
              (j) =>
                '<div class="amendment-item"><div class="amendment-meta"><span class="mono">' +
                (j.job_id
                  ? '<a href="' + jobHash(projectIdOf(card), j.job_id) + '" title="Open the job timeline">' + escapeHtml(j.job_id) + "</a>"
                  : "—") +
                '</span><span class="badge ' +
                statusBadgeClass(j.status) +
                '">' +
                escapeHtml(j.status) +
                "</span></div><div>" +
                escapeHtml((j.model || "—") + (j.reason ? " · " + j.reason : "")) +
                "</div>" +
                (j.usage ? usageCell(j) : "") +
                (j.error_excerpt
                  ? '<div class="roster-error">' + escapeHtml(j.error_excerpt) + "</div>"
                  : "") +
                "</div>"
            )
            .join("") +
          "</section>"
      );
    }

    document.getElementById("detail-content").innerHTML = parts.join("");
  }

  function closeDetailPane(updateHash) {
    document.getElementById("detail-pane").hidden = true;
    state.taskId = null;
    if (updateHash && state.projectId) {
      window.location.hash = projectHash(state.projectId);
    }
    renderOverview();
    renderCards();
  }

  // --- Job timeline view ---

  const STAGE_TITLES = {
    queued: "Queued",
    worker_start: "Worker start",
    attempt: "Attempt",
    wait: "Wait",
    background_wait: "Background wait",
    model_turn: "Turn",
    tool: "Tool",
    omitted: "Not shown",
    stall: "Stalled",
    identity: "Commit identity",
    fetch_back: "Fetch back",
    verify: "Verify",
    wake: "Controller wake",
  };

  const TIMING_NOTES = {
    recorded: "Both ends of this step were recorded.",
    open: "Still running: measured up to the last refresh.",
    instant: "A point in time.",
    pending: "Requested; delivery not yet recorded.",
    bounded: "Only an upper bound is known: the step lies inside the shaded window.",
    duration_only: "The length was measured, the start was not recorded.",
    unrecorded: "No time was recorded for this step; it is shown in order only.",
  };

  const DATA_LABELS = {
    "gen_ai.usage.input_tokens": "Input tokens",
    "gen_ai.usage.output_tokens": "Output tokens",
    "gen_ai.usage.cache_read.input_tokens": "Cache read tokens",
    "gen_ai.usage.cache_creation.input_tokens": "Cache write tokens",
    "gen_ai.usage.reasoning.output_tokens": "Reasoning tokens",
    "gen_ai.request.model": "Model",
    "gen_ai.operation.name": "Operation",
    "gen_ai.tool.name": "Tool name",
    cache_hit_ratio: "Cache hit",
    total_tokens: "Total tokens",
  };

  function stageTone(step) {
    const d = step.data || {};
    const status = String(d.status || "").toLowerCase();
    switch (step.stage) {
      case "attempt":
        if (status === "completed") return "ok";
        if (status === "running") return "info";
        if (status === "retrying") return "warn";
        return status ? "danger" : "info";
      case "wait":
      case "background_wait":
        return "warn";
      case "verify":
        return status === "pass" ? "ok" : status === "fail" || status === "error" ? "danger" : "muted";
      case "wake":
        return status === "failed" ? "danger" : "info";
      case "stall":
        return "danger";
      case "tool":
        return status === "failed" ? "danger" : "muted";
      case "fetch_back":
      case "identity":
        return status === "ok" || status === "rewritten" ? "ok" : "muted";
      default:
        return "muted";
    }
  }

  function stageTitle(step) {
    const d = step.data || {};
    if (step.stage === "attempt") return "Attempt " + (d.attempt != null ? d.attempt : "");
    if (step.stage === "model_turn") return "Turn " + (d.turn != null ? d.turn : "");
    if (step.stage === "wait") return d.kind === "retry" ? "Wait · retry" : "Wait · auto-resume";
    return STAGE_TITLES[step.stage] || step.stage;
  }

  function stageSummary(step) {
    const d = step.data || {};
    const bits = [];
    switch (step.stage) {
      case "queued":
        bits.push("dispatch to runner start");
        break;
      case "worker_start":
        bits.push("runner start to worker process");
        break;
      case "attempt":
        if (d.status) bits.push(d.status);
        if (d.failure_class) bits.push(d.failure_class);
        else if (d.reason) bits.push(d.reason);
        if (d.turns) bits.push(d.turns + (d.turns === 1 ? " turn" : " turns"));
        break;
      case "wait":
        if (d.reason) bits.push(d.reason);
        if (d.mode && d.kind === "retry") bits.push(d.mode);
        if (d.resume_at) bits.push("resume " + shortTime(d.resume_at).slice(11, 19));
        break;
      case "background_wait":
        bits.push("worker background work");
        break;
      case "stall":
        if (d.kind) bits.push(d.kind);
        if (d.message) bits.push(d.message);
        break;
      case "identity":
        if (d.status) bits.push(d.status);
        if (d.rewritten != null) bits.push(d.rewritten + " rewritten");
        break;
      case "fetch_back":
        if (d.status) bits.push(d.status);
        if (d.verified != null) bits.push(d.verified + " verified");
        if (d.missing) bits.push(d.missing + " missing");
        break;
      case "verify":
        if (d.sentence) bits.push(/^zh/i.test(navigator.language) ? d.sentence.zh : d.sentence.en);
        else if (d.status) bits.push(d.status);
        if (d.passed != null) bits.push(d.passed + " passed");
        if (d.failed) bits.push(d.failed + " failed");
        break;
      case "wake":
        if (d.status) bits.push(d.status);
        if (d.attempts > 1) bits.push(d.attempts + " tries");
        break;
      case "omitted":
        bits.push(
          d.count + " " + (d.omitted === "tool" ? "tool calls" : "turns") + " not shown (bounded)"
        );
        break;
      default:
        break;
    }
    return bits.join(" · ");
  }

  function stepKey(step) {
    const d = step.data || {};
    return [
      step.stage,
      d.attempt_id || d.attempt || "",
      d.turn || "",
      d.i || "",
      d.omitted || "",
      step.started_at || "",
    ].join("|");
  }

  function isOpen(key, fallback) {
    return state.openState.has(key) ? state.openState.get(key) : fallback;
  }

  function dataValueHtml(value) {
    if (value == null || value === "") return "";
    if (typeof value === "object") {
      return '<pre class="tl-pre">' + escapeHtml(JSON.stringify(value, null, 2)) + "</pre>";
    }
    if (typeof value === "boolean") return value ? "yes" : "no";
    return escapeHtml(value);
  }

  function dataRows(step) {
    const d = step.data || {};
    const rows = [];
    Object.keys(d).forEach((key) => {
      if (key === "timing" || key === "bound_ms") return;
      const value = d[key];
      if (value == null || value === "" || (Array.isArray(value) && !value.length)) return;
      let shown = value;
      if (key === "cache_hit_ratio") shown = formatPercent(value);
      else if (/_ms$/.test(key)) shown = formatMs(value);
      else if (/_tokens$/.test(key) || /\.input_tokens$|\.output_tokens$/.test(key)) shown = formatCount(value) + " (" + value + ")";
      const label = DATA_LABELS[key] || key.replace(/_/g, " ");
      const code = key === "text" || key === "attempt_id" || key === "commit";
      rows.push(
        "<dt>" +
          escapeHtml(label) +
          "</dt><dd" +
          (code ? ' class="mono"' : "") +
          ">" +
          dataValueHtml(shown) +
          "</dd>"
      );
    });
    return rows.join("");
  }

  function timingLabel(step) {
    const d = step.data || {};
    if (step.duration_ms != null) return formatMs(step.duration_ms);
    if (d.timing === "bounded" && d.bound_ms != null) return "≤ " + formatMs(d.bound_ms);
    if (d.timing === "instant") return "instant";
    if (d.timing === "pending") return "pending";
    return "unrecorded";
  }

  function barHtml(step, span) {
    const d = step.data || {};
    const tone = stageTone(step);
    if (!span || step.offset_ms == null) {
      return '<span class="tl-track tl-track-none" aria-hidden="true"></span>';
    }
    const pct = (ms) => Math.min(100, Math.max(0, (ms / span) * 100));
    const left = pct(step.offset_ms);
    let width = null;
    let cls = "tl-bar tl-bar-" + tone;
    if (step.duration_ms != null && d.timing !== "instant") {
      width = Math.max(pct(step.duration_ms), 0.5);
      if (d.timing === "open") cls += " is-open";
    } else if (d.timing === "bounded" && d.bound_ms != null) {
      width = Math.max(pct(d.bound_ms), 0.5);
      cls += " is-bounded";
    } else {
      cls = "tl-tick tl-bar-" + tone;
      width = 0;
    }
    const clamped = Math.min(width, 100 - left);
    return (
      '<span class="tl-track" aria-hidden="true"><span class="' +
      cls +
      '" style="left:' +
      left.toFixed(3) +
      "%;" +
      (clamped > 0 ? "width:" + clamped.toFixed(3) + "%" : "") +
      '"></span></span>'
    );
  }

  function tokenBarHtml(step, maxTokens) {
    const d = step.data || {};
    const input = d["gen_ai.usage.input_tokens"];
    const output = d["gen_ai.usage.output_tokens"];
    if (!d.usage_reported || input == null || !maxTokens) {
      return '<span class="tl-track tl-track-none" aria-hidden="true"></span>';
    }
    const cached = Math.min(d["gen_ai.usage.cache_read.input_tokens"] || 0, input);
    const pct = (n) => ((n / maxTokens) * 100).toFixed(3);
    return (
      '<span class="tl-track tl-track-tokens" aria-hidden="true">' +
      '<span class="tl-seg tl-seg-cached" style="width:' + pct(cached) + '%"></span>' +
      '<span class="tl-seg tl-seg-input" style="width:' + pct(input - cached) + '%"></span>' +
      '<span class="tl-seg tl-seg-output" style="width:' + pct(output || 0) + '%"></span></span>'
    );
  }

  function stepRowHtml(step, ctx) {
    const d = step.data || {};
    const key = stepKey(step);
    const child = step.stage === "model_turn" || step.stage === "tool" || step.stage === "omitted";
    const tone = stageTone(step);
    const failed =
      (step.stage === "tool" && d.status === "failed") ||
      (step.stage === "attempt" && tone === "danger") ||
      (step.stage === "verify" && tone === "danger");
    let label = '<span class="tl-name">' + escapeHtml(stageTitle(step)) + "</span>";
    let sub = escapeHtml(stageSummary(step));
    let bar;
    let right;
    if (step.stage === "tool") {
      label =
        '<span class="tl-name"><span class="badge badge-muted tl-kind">' +
        escapeHtml(d.kind === "mcp_tool" ? "mcp" : d.kind === "command" ? "cmd" : d.kind || "tool") +
        "</span></span>";
      sub =
        '<span class="mono tl-text">' +
        escapeHtml(d.kind === "command" ? d.text || "" : (d.name || "") + (d.text ? " " + d.text : "")) +
        "</span>";
      bar = "";
      right = d.status === "failed"
        ? '<span class="badge badge-danger">' + (d.exit_code != null ? "exit " + escapeHtml(d.exit_code) : "failed") + "</span>"
        : '<span class="tl-unrecorded">unrecorded</span>';
    } else if (step.stage === "model_turn") {
      const tokens = d.usage_reported
        ? formatCount(d["gen_ai.usage.input_tokens"]) +
          " in · " +
          formatCount(d["gen_ai.usage.output_tokens"]) +
          " out" +
          (d.cache_hit_ratio != null ? " · " + formatPercent(d.cache_hit_ratio) + " cached" : "")
        : d.in_progress
        ? "in progress"
        : "no usage reported";
      sub = escapeHtml(
        tokens + (d.tool_calls ? " · " + d.tool_calls + " tool calls" : "") + (d.cumulative ? " · cumulative" : "")
      );
      bar = tokenBarHtml(step, ctx.maxTokens);
      right = '<span class="tl-unrecorded">unrecorded</span>';
    } else if (step.stage === "omitted") {
      bar = "";
      right = "";
    } else {
      bar = barHtml(step, ctx.span);
      const note = step.duration_ms == null && d.timing !== "bounded" && d.timing !== "instant" && d.timing !== "pending";
      right = note
        ? '<span class="tl-unrecorded">unrecorded</span>'
        : '<span class="tl-dur-text">' + escapeHtml(timingLabel(step)) + "</span>";
    }
    const offset = step.offset_ms != null ? "+" + formatMs(step.offset_ms) : "";
    const rows = dataRows(step);
    const timing = TIMING_NOTES[d.timing] || "";
    const body =
      '<div class="tl-body">' +
      (timing ? '<p class="tl-timing-note">' + escapeHtml(timing) + "</p>" : "") +
      (rows ? '<dl class="tl-kv">' + rows + "</dl>" : "") +
      "</div>";
    return (
      '<li class="tl-item tl-' +
      safeClass(step.stage) +
      (child ? " tl-child" : "") +
      (failed ? " is-failed" : "") +
      '"><details class="tl-details" data-key="' +
      escapeHtml(key) +
      '"' +
      (isOpen(key, false) ? " open" : "") +
      '><summary class="tl-row"><span class="tl-label">' +
      '<span class="tl-dot tl-dot-' +
      tone +
      '" aria-hidden="true"></span>' +
      label +
      (sub ? '<span class="tl-sub">' + sub + "</span>" : "") +
      '</span><span class="tl-offset">' +
      escapeHtml(offset) +
      "</span>" +
      (bar || '<span class="tl-track tl-track-none" aria-hidden="true"></span>') +
      '<span class="tl-dur">' +
      right +
      "</span></summary>" +
      body +
      "</details></li>"
    );
  }

  function timelineHtml(data) {
    const steps = data.steps || [];
    if (!steps.length) {
      return (
        '<div class="empty-state jv-empty">Nothing was recorded for this job yet: no dispatch times, ' +
        "attempts or output.</div>"
      );
    }
    const span = Math.max(data.span_ms || 0, (data.job && data.job.total_duration_ms) || 0);
    const maxTokens = steps.reduce((max, step) => {
      const v = step.stage === "model_turn" ? step.data["gen_ai.usage.input_tokens"] : null;
      const out = step.stage === "model_turn" ? step.data["gen_ai.usage.output_tokens"] || 0 : 0;
      return v != null ? Math.max(max, v + out) : max;
    }, 0);
    const ctx = { span, maxTokens };
    const out = [];
    let index = 0;
    while (index < steps.length) {
      const step = steps[index];
      out.push(stepRowHtml(step, ctx));
      index += 1;
      if (step.stage !== "attempt") continue;
      const group = [];
      while (
        index < steps.length &&
        (steps[index].stage === "model_turn" || steps[index].stage === "tool" || steps[index].stage === "omitted")
      ) {
        group.push(steps[index]);
        index += 1;
      }
      if (!group.length) continue;
      const turns = group.filter((g) => g.stage === "model_turn").length;
      const tools = group.filter((g) => g.stage === "tool").length;
      const key = "group|" + stepKey(step);
      out.push(
        '<li class="tl-item tl-group"><details class="tl-details tl-group-details" data-key="' +
          escapeHtml(key) +
          '"' +
          (isOpen(key, group.length <= 14) ? " open" : "") +
          '><summary class="tl-group-summary">Model turns and tool calls <span class="count-chip">' +
          escapeHtml(turns + (turns === 1 ? " turn" : " turns") + " · " + tools + (tools === 1 ? " call" : " calls")) +
          '</span><span class="tl-group-note">output rows carry no timestamps: in order, not to scale</span></summary>' +
          '<ol class="tl-list tl-children">' +
          group.map((g) => stepRowHtml(g, ctx)).join("") +
          "</ol></details></li>"
      );
    }
    return '<ol class="tl-list">' + out.join("") + "</ol>";
  }

  function statHtml(label, value, sub, tone) {
    return (
      '<div class="jv-stat' +
      (tone ? " jv-stat-" + tone : "") +
      '"><dt>' +
      escapeHtml(label) +
      "</dt><dd>" +
      value +
      (sub ? '<span class="jv-stat-sub">' + sub + "</span>" : "") +
      "</dd></div>"
    );
  }

  function jobHeaderHtml(data) {
    const job = data.job || {};
    const usage = data.usage || {};
    const behaviour = data.behaviour || {};
    const outcomeTone = statusBadgeClass(job.status);
    const reasonBits = [job.failure_class, job.reason].filter(Boolean);
    const reported = usage.usage_reported;
    const stats = [
      statHtml(
        "Outcome",
        '<span class="badge ' + outcomeTone + '">' + escapeHtml(job.status || "unknown") + "</span>",
        escapeHtml(reasonBits.join(" · ") || (job.exit_code != null ? "exit " + job.exit_code : ""))
      ),
      statHtml(
        job.running ? "Elapsed" : "Total duration",
        escapeHtml(formatMs(job.total_duration_ms)),
        job.attempts > 1
          ? escapeHtml(job.attempts + " attempts" + (usage.auto_resumes ? ", " + usage.auto_resumes + " auto-resumes" : ""))
          : ""
      ),
      statHtml(
        "Tokens",
        reported ? escapeHtml(formatCount(usage.total_tokens)) : '<span class="tl-unrecorded">not reported</span>',
        reported
          ? escapeHtml(
              formatCount(usage["gen_ai.usage.input_tokens"]) +
                " in · " +
                formatCount(usage["gen_ai.usage.output_tokens"]) +
                " out"
            )
          : "",
      ),
      statHtml(
        "Cache hit",
        reported && usage.cache_hit_ratio != null ? escapeHtml(formatPercent(usage.cache_hit_ratio)) : "—",
        reported
          ? escapeHtml(formatCount(usage["gen_ai.usage.cache_read.input_tokens"]) + " cached tokens")
          : ""
      ),
      statHtml("Turns", escapeHtml(usage.turns != null ? usage.turns : "—"), usage.sessions ? escapeHtml(usage.sessions + (usage.sessions === 1 ? " session" : " sessions")) : ""),
      statHtml(
        "Tool calls",
        escapeHtml(usage.tool_calls != null ? usage.tool_calls : "—"),
        usage.tool_calls_failed ? escapeHtml(usage.tool_calls_failed + " failed") : "",
        usage.tool_calls_failed ? "warn" : ""
      ),
      statHtml("Model", '<span class="mono">' + escapeHtml(job.model || "—") + "</span>", escapeHtml([job.channel, job.effort].filter(Boolean).join(" · "))),
    ].join("");
    const warnings = behaviour.warnings || [];
    const behaviourHtml = warnings.length
      ? '<ul class="jv-warnings" aria-label="Behaviour warnings">' +
        warnings
          .map(
            (w) =>
              '<li><span class="badge badge-warn">' +
              escapeHtml(w.check_id || "warning") +
              "</span> " +
              escapeHtml(w.message || "") +
              "</li>"
          )
          .join("") +
        "</ul>"
      : '<p class="jv-clean">No behaviour warnings' +
        (behaviour.source === "live" ? " so far (read from the output)." : ".") +
        "</p>";
    return (
      '<dl class="jv-stats">' +
      stats +
      "</dl>" +
      (job.error_excerpt ? '<div class="roster-error jv-error">' + escapeHtml(job.error_excerpt) + "</div>" : "") +
      '<div class="jv-behaviour"><h3>Behaviour</h3>' +
      behaviourHtml +
      "</div>"
    );
  }

  function legendHtml(data) {
    const bounds = data.bounds || {};
    const tools = bounds.tool_steps || {};
    const turns = bounds.model_turns || {};
    const none = !tools.total && !turns.total;
    return (
      '<div class="tl-legend" aria-label="How to read the timeline">' +
      '<span><i class="tl-key tl-key-bar"></i> recorded span</span>' +
      '<span><i class="tl-key tl-key-bounded"></i> upper bound only</span>' +
      '<span><i class="tl-key tl-key-unrecorded"></i> unrecorded: in order, not to scale</span>' +
      (none
        ? '<span class="tl-legend-note">No model turns or tool calls were found in this job\'s output.</span>'
        : "") +
      (tools.total > tools.shown
        ? '<span class="tl-legend-note">Showing ' + escapeHtml(tools.shown) + " of " + escapeHtml(tools.total) + " tool calls.</span>"
        : "") +
      "</div>"
    );
  }

  function jobCrumbHtml(data) {
    const pid = state.projectId;
    const taskId = data.task_id || (data.job && data.job.task_id);
    return (
      '<nav class="jv-crumbs" aria-label="Breadcrumb"><a href="' +
      projectHash(pid) +
      '">' +
      escapeHtml(pid) +
      "</a>" +
      (taskId ? ' <span aria-hidden="true">/</span> <a href="' + cardHash(pid, taskId) + '">' + escapeHtml(taskId) + "</a>" : "") +
      ' <span aria-hidden="true">/</span> <span class="mono" aria-current="page">' +
      escapeHtml(data.job_id) +
      "</span></nav>"
    );
  }

  function renderJobView(data) {
    const body = document.getElementById("job-body");
    const active = document.activeElement;
    const focusKey =
      active && active.tagName === "SUMMARY" && body.contains(active)
        ? active.parentElement.getAttribute("data-key")
        : null;
    const job = data.job || {};
    document.getElementById("job-crumbs").innerHTML = jobCrumbHtml(data);
    document.getElementById("job-title").textContent = "Job " + data.job_id;
    document
      .getElementById("job-back")
      .setAttribute("href", data.task_id ? cardHash(state.projectId, data.task_id) : projectHash(state.projectId));
    const badge = document.getElementById("job-status");
    badge.textContent = job.status || "unknown";
    badge.className = "badge " + statusBadgeClass(job.status);
    const live = document.getElementById("job-live");
    live.hidden = !job.running;
    document.getElementById("job-header").innerHTML = jobHeaderHtml(data);
    body.innerHTML =
      '<div class="jv-timeline-head"><h3>Timeline</h3>' +
      legendHtml(data) +
      "</div>" +
      timelineHtml(data);
    if (focusKey) {
      const again = Array.from(body.querySelectorAll("details[data-key]")).find(
        (el) => el.getAttribute("data-key") === focusKey
      );
      if (again && again.firstElementChild) again.firstElementChild.focus({ preventScroll: true });
    }
  }

  function stopJobTimer() {
    if (state.jobTimer) {
      clearInterval(state.jobTimer);
      state.jobTimer = null;
    }
  }

  function showJobMessage(title, text) {
    document.getElementById("job-title").textContent = title;
    document.getElementById("job-status").textContent = "";
    document.getElementById("job-status").className = "badge";
    document.getElementById("job-live").hidden = true;
    document.getElementById("job-crumbs").innerHTML = state.projectId
      ? '<nav class="jv-crumbs"><a href="' + projectHash(state.projectId) + '">' + escapeHtml(state.projectId) + "</a></nav>"
      : "";
    document.getElementById("job-back").setAttribute("href", state.projectId ? projectHash(state.projectId) : "#/");
    document.getElementById("job-header").innerHTML = "";
    document.getElementById("job-body").innerHTML = '<div class="empty-state jv-empty">' + escapeHtml(text) + "</div>";
  }

  async function loadJobTimeline(projectId, jobId, initial) {
    if (initial) {
      state.jobSig = "";
      state.jobData = null;
      showJobMessage("Job " + jobId, "Loading timeline…");
    }
    let data;
    try {
      data = await apiGet(
        "/api/projects/" + encodeURIComponent(projectId) + "/jobs/" + encodeURIComponent(jobId) + "/timeline"
      );
    } catch (_e) {
      if (state.projectId === projectId && state.jobId === jobId && !state.jobData) {
        showJobMessage("Job not found", "No job " + jobId + " is recorded in this project.");
      }
      return;
    }
    if (state.projectId !== projectId || state.jobId !== jobId) return;
    const sig = JSON.stringify([data.job, data.steps, data.usage, data.behaviour, data.bounds]);
    const running = Boolean(data.job && data.job.running);
    if (running && !state.jobTimer) {
      state.jobTimer = setInterval(() => {
        if (state.jobId) loadJobTimeline(state.projectId, state.jobId, false).catch(() => {});
      }, 4000);
    } else if (!running) {
      stopJobTimer();
    }
    if (sig === state.jobSig) return;
    state.jobSig = sig;
    state.jobData = data;
    renderJobView(data);
  }

  function wireJobView() {
    const body = document.getElementById("job-body");
    // toggle does not bubble; capture it to remember what the reader opened.
    body.addEventListener(
      "toggle",
      (evt) => {
        const el = evt.target;
        if (el && el.matches && el.matches("details[data-key]")) {
          state.openState.set(el.getAttribute("data-key"), el.open);
        }
      },
      true
    );
    document.getElementById("job-copy-link").addEventListener("click", async () => {
      if (!state.projectId || !state.jobId) return;
      const url = window.location.origin + "/board/" + jobHash(state.projectId, state.jobId);
      const btn = document.getElementById("job-copy-link");
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(url);
          btn.textContent = "Copied";
          setTimeout(() => {
            btn.textContent = "Link";
          }, 1200);
        }
      } catch (_e) {
        // Ignore clipboard errors.
      }
    });
    document.getElementById("job-expand-all").addEventListener("click", () => {
      const els = Array.from(body.querySelectorAll("details[data-key]"));
      const open = els.some((el) => !el.open);
      els.forEach((el) => {
        el.open = open;
        state.openState.set(el.getAttribute("data-key"), open);
      });
      document.getElementById("job-expand-all").textContent = open ? "Collapse all" : "Expand all";
    });
  }

  // --- Data loading & SSE + Polling fallback ---

  function stopLiveTransport() {
    if (state.sse) {
      state.sse.close();
      state.sse = null;
    }
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
    if (state.sseRetryTimer) {
      clearTimeout(state.sseRetryTimer);
      state.sseRetryTimer = null;
    }
  }

  function appendEvent(row) {
    if (!row || typeof row.cursor !== "number") return;
    if (state.seenCursors.has(row.cursor)) return;
    state.seenCursors.add(row.cursor);
    if (row.cursor > state.eventCursor) state.eventCursor = row.cursor;
    if (row.event) state.observedKinds.add(row.event);
    state.events.push(row);
    if (state.events.length > MAX_FEED_ITEMS) {
      state.events = state.events.slice(-MAX_FEED_ITEMS);
    }
  }

  function scheduleProjectRefresh() {
    if (state.refreshTimer) return;
    state.refreshTimer = setTimeout(async () => {
      state.refreshTimer = null;
      if (!state.projectId) return;
      await Promise.all([loadProjects(), loadOverviewAndCards(state.projectId)]);
      if (state.taskId) {
        await loadCardDetail(state.projectId, state.taskId);
      }
      if (state.jobId) {
        await loadJobTimeline(state.projectId, state.jobId, false);
      }
    }, 600);
  }

  function startPolling(projectId) {
    if (state.pollTimer) return;
    setConnStatus("polling", "Polling");
    state.pollTimer = setInterval(async () => {
      if (state.projectId !== projectId) return;
      try {
        const [jobsData, eventsData] = await Promise.all([
          apiGet("/api/projects/" + encodeURIComponent(projectId) + "/jobs"),
          apiGet(
            "/api/projects/" +
              encodeURIComponent(projectId) +
              "/events?since=" +
              encodeURIComponent(state.eventCursor)
          ),
        ]);
        state.jobs = jobsData.items || [];
        state.jobsLoadedAt = Date.now();
        renderRoster();
        const newEvents = eventsData.events || [];
        if (newEvents.length) {
          newEvents.forEach(appendEvent);
          syncKindFilterOptions();
          renderFeed();
          scheduleProjectRefresh();
        }
      } catch (_e) {
        setConnStatus("offline", "Disconnected");
      }
    }, POLL_INTERVAL_MS);
  }

  function startStream(projectId) {
    stopLiveTransport();
    if (typeof EventSource === "undefined") {
      startPolling(projectId);
      return;
    }
    setConnStatus("connecting", "Connecting");
    const url =
      "/api/stream?project=" +
      encodeURIComponent(projectId) +
      "&since=" +
      encodeURIComponent(state.eventCursor);
    const es = new EventSource(url);
    state.sse = es;

    es.addEventListener("ready", () => {
      if (state.projectId !== projectId) return;
      setConnStatus("live", "Live (SSE)");
    });

    es.addEventListener("journal", (evt) => {
      if (state.projectId !== projectId) return;
      try {
        const row = JSON.parse(evt.data);
        appendEvent(row);
        syncKindFilterOptions();
        renderFeed();
        scheduleProjectRefresh();
      } catch (_e) {
        // Ignore malformed event.
      }
    });

    es.addEventListener("jobs", (evt) => {
      if (state.projectId !== projectId) return;
      try {
        const payload = JSON.parse(evt.data);
        state.jobs = payload.items || [];
        state.jobsLoadedAt = Date.now();
        renderRoster();
      } catch (_e) {
        // Ignore malformed event.
      }
    });

    es.onerror = () => {
      if (state.sse !== es) return;
      es.close();
      state.sse = null;
      startPolling(projectId);
      state.sseRetryTimer = setTimeout(() => {
        if (state.projectId === projectId) {
          startStream(projectId);
        }
      }, 15000);
    };
  }

  async function loadProjects() {
    const data = await apiGet("/api/projects");
    state.projects = data.projects || [];
    renderProjects();
  }

  async function loadOverviewAndCards(projectId) {
    const params = new URLSearchParams();
    if (state.cardStatus) params.set("status", state.cardStatus);
    if (state.cardQuery) params.set("q", state.cardQuery);
    if (state.cardMilestone) params.set("milestone", state.cardMilestone);
    const [overview, cards] = await Promise.all([
      apiGet("/api/projects/" + encodeURIComponent(projectId)),
      apiGet("/api/projects/" + encodeURIComponent(projectId) + "/cards?" + params.toString()),
    ]);
    if (state.projectId !== projectId) return;
    state.overview = overview;
    state.cards = cards.items || [];
    renderOverview();
    renderCards();
  }

  async function loadCardDetail(projectId, taskId) {
    try {
      const card = await apiGet(
        "/api/projects/" + encodeURIComponent(projectId) + "/cards/" + encodeURIComponent(taskId)
      );
      if (state.projectId !== projectId || state.taskId !== taskId) return;
      renderCardDetail(card);
    } catch (_e) {
      document.getElementById("detail-pane").hidden = false;
      document.getElementById("detail-task-id").textContent = taskId;
      document.getElementById("detail-title").textContent = "Card not found";
      document.getElementById("detail-content").innerHTML =
        '<div class="empty-state">Unable to load card ' + escapeHtml(taskId) + ".</div>";
    }
  }

  async function selectProject(projectId, taskId, jobId) {
    const projectChanged = state.projectId !== projectId;
    const jobChanged = state.jobId !== (jobId || null);
    state.projectId = projectId;
    state.taskId = taskId || null;
    state.jobId = jobId || null;
    if (!state.jobId || jobChanged) stopJobTimer();

    const emptyHero = document.getElementById("empty-project-state");
    const projectView = document.getElementById("project-view");
    const jobView = document.getElementById("job-view");
    if (!projectId) {
      stopLiveTransport();
      stopJobTimer();
      emptyHero.hidden = false;
      projectView.hidden = true;
      jobView.hidden = true;
      document.getElementById("detail-pane").hidden = true;
      document.getElementById("active-project-crumb").hidden = true;
      document.title = "Continuity Board";
      renderProjects();
      return;
    }

    emptyHero.hidden = true;
    projectView.hidden = Boolean(state.jobId);
    jobView.hidden = !state.jobId;
    document.title = state.jobId ? "Job " + state.jobId + " · Continuity Board" : "Continuity Board";
    renderProjects();

    if (projectChanged) {
      state.events = [];
      state.seenCursors = new Set();
      state.eventCursor = 0;
      state.selectedCardIndex = -1;
      state.cardMilestone = "";

      const [jobsData, eventsData] = await Promise.all([
        apiGet("/api/projects/" + encodeURIComponent(projectId) + "/jobs"),
        apiGet("/api/projects/" + encodeURIComponent(projectId) + "/events"),
        loadOverviewAndCards(projectId),
      ]);
      if (state.projectId !== projectId) return;
      state.jobs = jobsData.items || [];
      state.jobsLoadedAt = Date.now();
      (eventsData.events || []).forEach(appendEvent);
      if (typeof eventsData.high_water_cursor === "number" && eventsData.high_water_cursor > state.eventCursor) {
        state.eventCursor = eventsData.high_water_cursor;
      }
      syncKindFilterOptions();
      renderRoster();
      renderFeed();
      startStream(projectId);
    } else {
      renderOverview();
      renderCards();
    }

    if (state.jobId) {
      document.getElementById("detail-pane").hidden = true;
      const crumb = document.getElementById("active-project-crumb");
      crumb.hidden = false;
      crumb.textContent = projectId + " / job " + state.jobId;
      if (jobChanged || projectChanged || !state.jobData) {
        await loadJobTimeline(projectId, state.jobId, true);
      }
      return;
    }
    if (state.taskId) {
      await loadCardDetail(projectId, state.taskId);
    } else {
      document.getElementById("detail-pane").hidden = true;
    }
  }

  async function applyRoute() {
    const route = parseRoute(window.location.hash);
    if (!route.projectId && state.projects.length) {
      window.location.hash = projectHash(state.projects[0].project_id);
      return;
    }
    await selectProject(route.projectId, route.taskId, route.jobId);
  }

  // --- Event listeners & keyboard shortcuts ---

  function setSidebarOpen(open) {
    const sidebar = document.getElementById("sidebar");
    const backdrop = document.getElementById("sidebar-backdrop");
    const toggle = document.getElementById("menu-toggle");
    sidebar.classList.toggle("open", open);
    backdrop.hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
  }

  function wireEvents() {
    window.addEventListener("hashchange", () => {
      setSidebarOpen(false);
      applyRoute().catch(() => {});
    });

    document.getElementById("menu-toggle").addEventListener("click", () => {
      const open = !document.getElementById("sidebar").classList.contains("open");
      setSidebarOpen(open);
    });
    document.getElementById("sidebar-backdrop").addEventListener("click", () => setSidebarOpen(false));
    document.getElementById("theme-toggle").addEventListener("click", toggleTheme);

    document.getElementById("refresh-btn").addEventListener("click", () => {
      if (!state.projectId) {
        loadProjects().catch(() => {});
        return;
      }
      Promise.all([
        loadProjects(),
        loadOverviewAndCards(state.projectId),
        apiGet("/api/projects/" + encodeURIComponent(state.projectId) + "/jobs").then((d) => {
          state.jobs = d.items || [];
          state.jobsLoadedAt = Date.now();
          renderRoster();
        }),
      ]).catch(() => {});
      if (state.taskId) loadCardDetail(state.projectId, state.taskId).catch(() => {});
    });

    const helpModal = document.getElementById("help-modal");
    document.getElementById("help-toggle").addEventListener("click", () => {
      helpModal.hidden = !helpModal.hidden;
    });
    document.getElementById("help-close").addEventListener("click", () => {
      helpModal.hidden = true;
    });
    helpModal.addEventListener("click", (evt) => {
      if (evt.target === helpModal) helpModal.hidden = true;
    });

    document.getElementById("roster-show-recent").addEventListener("change", (evt) => {
      state.showRecentJobs = Boolean(evt.target.checked);
      renderRoster();
    });

    document.getElementById("status-counts").addEventListener("click", (evt) => {
      const btn = evt.target.closest("[data-status-jump]");
      if (!btn || !state.projectId) return;
      state.cardStatus = btn.getAttribute("data-status-jump");
      document.getElementById("card-status-filter").value = state.cardStatus;
      loadOverviewAndCards(state.projectId).catch(() => {});
    });

    document.getElementById("card-status-filter").addEventListener("change", (evt) => {
      state.cardStatus = evt.target.value;
      if (state.projectId) loadOverviewAndCards(state.projectId).catch(() => {});
    });

    document.getElementById("card-milestone-filter").addEventListener("change", (evt) => {
      state.cardMilestone = evt.target.value;
      if (state.projectId) loadOverviewAndCards(state.projectId).catch(() => {});
    });

    let searchDebounce = null;
    document.getElementById("card-search").addEventListener("input", (evt) => {
      state.cardQuery = evt.target.value;
      clearTimeout(searchDebounce);
      searchDebounce = setTimeout(() => {
        if (state.projectId) loadOverviewAndCards(state.projectId).catch(() => {});
      }, 150);
    });

    document.getElementById("cards-tbody").addEventListener("click", (evt) => {
      const row = evt.target.closest("tr[data-task-id]");
      if (!row || !state.projectId) return;
      state.selectedCardIndex = Number(row.getAttribute("data-index"));
      window.location.hash = cardHash(state.projectId, row.getAttribute("data-task-id"));
    });

    document.getElementById("feed-follow").addEventListener("change", (evt) => {
      state.follow = Boolean(evt.target.checked);
      if (state.follow) renderFeed();
    });
    document.getElementById("feed-kind-filter").addEventListener("change", (evt) => {
      state.feedKind = evt.target.value;
      renderFeed();
    });
    document.getElementById("feed-card-filter").addEventListener("input", (evt) => {
      state.feedCard = evt.target.value.trim();
      renderFeed();
    });
    document.getElementById("feed-model-filter").addEventListener("input", (evt) => {
      state.feedModel = evt.target.value.trim();
      renderFeed();
    });

    wireJobView();
    document.getElementById("detail-close").addEventListener("click", () => closeDetailPane(true));
    document.getElementById("detail-copy-link").addEventListener("click", async () => {
      if (!state.projectId || !state.taskId) return;
      const url = window.location.origin + "/" + cardHash(state.projectId, state.taskId);
      const btn = document.getElementById("detail-copy-link");
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(url);
          btn.textContent = "Copied";
          setTimeout(() => {
            btn.textContent = "Link";
          }, 1200);
        }
      } catch (_e) {
        // Ignore clipboard errors.
      }
    });

    document.addEventListener("keydown", (evt) => {
      const tag = (evt.target && evt.target.tagName) || "";
      const typing = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
      if (evt.key === "Escape") {
        if (!helpModal.hidden) {
          helpModal.hidden = true;
          return;
        }
        if (typing) {
          evt.target.blur();
          return;
        }
        if (state.jobId && state.projectId) {
          const owner = state.jobData && state.jobData.task_id;
          window.location.hash = owner ? cardHash(state.projectId, owner) : projectHash(state.projectId);
          return;
        }
        if (state.taskId) closeDetailPane(true);
        return;
      }
      if (typing || evt.ctrlKey || evt.metaKey || evt.altKey) return;

      if (evt.key === "/") {
        evt.preventDefault();
        document.getElementById("card-search").focus();
      } else if (evt.key === "?") {
        evt.preventDefault();
        helpModal.hidden = !helpModal.hidden;
      } else if (evt.key === "t") {
        toggleTheme();
      } else if (evt.key === "r") {
        document.getElementById("refresh-btn").click();
      } else if (evt.key === "f") {
        const box = document.getElementById("feed-follow");
        box.checked = !box.checked;
        state.follow = box.checked;
        renderFeed();
      } else if (evt.key === "j" || evt.key === "ArrowDown") {
        if (!state.cards.length) return;
        evt.preventDefault();
        state.selectedCardIndex = Math.min(state.cards.length - 1, state.selectedCardIndex + 1);
        renderCards();
      } else if (evt.key === "k" || evt.key === "ArrowUp") {
        if (!state.cards.length) return;
        evt.preventDefault();
        state.selectedCardIndex = Math.max(0, state.selectedCardIndex - 1);
        renderCards();
      } else if (evt.key === "Enter" && state.selectedCardIndex >= 0 && state.cards[state.selectedCardIndex]) {
        evt.preventDefault();
        window.location.hash = cardHash(state.projectId, state.cards[state.selectedCardIndex].task_id);
      }
    });

    // Live-tick silent durations every second when active jobs exist.
    state.tickTimer = setInterval(() => {
      if (state.jobs.some(isJobActive)) {
        renderRoster();
      }
    }, 1000);
  }

  async function boot() {
    initTheme();
    wireEvents();
    try {
      await loadProjects();
      await applyRoute();
    } catch (_e) {
      setConnStatus("offline", "Error");
    }
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
