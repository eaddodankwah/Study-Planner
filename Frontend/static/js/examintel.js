/*
 * EXAMINTEL live job progress.
 * Pages render a [data-ei-job] panel with the queued job id; this script polls
 * the small JSON API and refreshes the page once a job finishes so the newly
 * stored topics/forecasts/questions are shown. No-op on other pages.
 */
(function () {
  "use strict";

  const panels = document.querySelectorAll("[data-ei-job]");
  if (!panels.length) return;

  const POLL_MS = 2500;

  function label(status) {
    return status ? status.charAt(0).toUpperCase() + status.slice(1) : "Queued";
  }

  function badgeClass(status) {
    if (status === "done") return "ei-badge ei-badge--success";
    if (status === "error") return "ei-badge ei-badge--error";
    return "ei-badge ei-badge--warn";
  }

  function summary(result) {
    if (!result) return "Results saved.";
    if (result.forecast_id) return "Forecast saved.";
    if (result.topics != null) {
      return "Finished: " + result.topics + " topic(s), " + (result.questions || 0) + " question(s).";
    }
    if (result.questions != null) return "Finished: " + result.questions + " question(s) created.";
    return "Results saved.";
  }

  panels.forEach(function (panel) {
    const id = panel.getAttribute("data-ei-job");
    const statusEl = panel.querySelector("[data-ei-job-status]");
    const barEl = panel.querySelector("[data-ei-job-bar]");
    const detailEl = panel.querySelector("[data-ei-job-detail]");
    const errorEl = panel.querySelector("[data-ei-job-error]");
    let finished = false;

    async function poll() {
      if (finished) return;
      try {
        const response = await fetch("/api/examintel/jobs/" + encodeURIComponent(id), {
          headers: { Accept: "application/json" },
          credentials: "same-origin"
        });
        if (!response.ok) throw new Error("HTTP " + response.status);
        const job = await response.json();

        if (statusEl) {
          statusEl.textContent = label(job.status);
          statusEl.className = badgeClass(job.status);
        }
        if (barEl) barEl.style.width = (Number(job.progress) || 0) + "%";

        if (job.status === "done") {
          finished = true;
          if (detailEl) detailEl.textContent = summary(job.result);
          window.location.reload();
          return;
        }
        if (job.status === "error") {
          finished = true;
          if (detailEl) detailEl.textContent = "The job could not complete.";
          if (errorEl) {
            errorEl.hidden = false;
            errorEl.textContent = job.error || "An unknown error occurred.";
          }
          return;
        }
        if (detailEl) {
          detailEl.textContent = job.status === "running"
            ? "Working… " + (Number(job.progress) || 0) + "%"
            : "Waiting for a worker to pick up the job…";
        }
      } catch (error) {
        if (detailEl) detailEl.textContent = "Progress check failed (" + error.message + "). Retrying…";
      }
      window.setTimeout(poll, POLL_MS);
    }

    poll();
  });
})();
