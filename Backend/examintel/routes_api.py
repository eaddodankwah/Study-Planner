"""Small JSON API for ExamIntel page polling and exports.

Endpoints are session-gated and scoped to the signed-in user. They expose job
status, live counts and portable report exports — never another user's data.
"""

import json
import os
import sys
from datetime import datetime, timezone

from flask import Blueprint, Response, abort, jsonify, request, session

if os.path.dirname(os.path.dirname(os.path.abspath(__file__))) not in sys.path:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from . import config, repository as repo  # noqa: E402

examintel_api = Blueprint("examintel_api", __name__, url_prefix="/api/examintel")


@examintel_api.before_request
def _auth():
    if not session.get("user_id"):
        return jsonify({"error": "unauthorized"}), 401


def _uid():
    return session["user_id"]


def _workspace_or_404(workspace_id):
    ws = repo.get_workspace(_uid(), workspace_id)
    if not ws:
        abort(404)
    return ws


@examintel_api.get("/jobs/<job_id>")
def job_status(job_id):
    job = repo.get_job(_uid(), job_id)
    if not job:
        abort(404)
    return jsonify({
        "id": job["id"], "kind": job["kind"], "status": job["status"],
        "progress": job["progress"] or 0, "error": job.get("error") or "",
        "result": repo.loads(job.get("result"), {}),
    })


@examintel_api.get("/workspaces/<workspace_id>/jobs")
def workspace_jobs(workspace_id):
    _workspace_or_404(workspace_id)
    return jsonify({"jobs": [
        {
            "id": j["id"], "kind": j["kind"], "status": j["status"],
            "progress": j["progress"] or 0, "error": j.get("error") or "",
        }
        for j in repo.list_jobs(_uid(), workspace_id, 10)
    ]})


@examintel_api.get("/workspaces/<workspace_id>/overview")
def workspace_overview(workspace_id):
    _workspace_or_404(workspace_id)
    uid = _uid()
    forecast = repo.latest_forecast(uid, workspace_id)
    return jsonify({
        "documents": len(repo.list_documents(uid, workspace_id)),
        "topics": len(repo.list_topics(uid, workspace_id)),
        "questions": len(repo.list_exam_questions(uid, workspace_id)),
        "practice_questions": len(repo.list_generated(uid, workspace_id)),
        "forecast_id": forecast["id"] if forecast else None,
        "model_version": config.BRAND["model_version"],
    })


@examintel_api.get("/export/<workspace_id>")
def export_workspace(workspace_id):
    ws = _workspace_or_404(workspace_id)
    snapshot = repo.workspace_snapshot(_uid(), workspace_id)
    snapshot["exported_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    snapshot["model_version"] = config.BRAND["model_version"]
    payload = json.dumps(snapshot, indent=2, ensure_ascii=False, default=str)
    filename = "".join(c if c.isalnum() else "-" for c in ws["title"]).strip("-")[:60] or "workspace"
    return Response(
        payload, mimetype="application/json",
        headers={"Content-Disposition": f'attachment; filename="examintel-{filename}.json"'},
    )


@examintel_api.get("/report/<workspace_id>.md")
def report_markdown(workspace_id):
    ws = _workspace_or_404(workspace_id)
    uid = _uid()
    snapshot = repo.workspace_snapshot(uid, workspace_id)
    lines = [
        f"# {ws['title']} — ExamIntel report",
        "",
        f"**Course:** {ws.get('code', '')} · {ws.get('institution', '')}",
        f"**Generated:** {datetime.now(timezone.utc).isoformat(timespec='seconds')}",
        f"**Model version:** {config.BRAND['model_version']}",
        "",
        "## Data coverage",
        f"- {len(snapshot['documents'])} document(s)",
        f"- {len(snapshot['topics'])} topic(s)",
        f"- {len(snapshot['questions'])} extracted examination question(s)",
        "",
        "## Topic forecast",
        "",
        "| Rank | Topic | Score | Priority | Confidence |",
        "| --- | --- | --- | --- | --- |",
    ]
    forecast = snapshot["forecasts"][0] if snapshot["forecasts"] else None
    if forecast:
        for item in forecast["items"]:
            lines.append(
                f"| {item['rank']} | {item['topic_name']} | {item['score']:.2f} | "
                f"{item['priority']} | {item['confidence']} |"
            )
    else:
        lines.append("| — | No forecast yet | — | — | — |")
    lines += ["", "## Method and limitations", ""]
    lines.extend(f"- {limitation}" for limitation in config.LIMITATIONS)
    lines += [
        "", "Scores are uncalibrated and are not probabilities.",
        "Sources are listed in the JSON export with document and question references.",
    ]
    return Response(
        "\n".join(lines) + "\n", mimetype="text/markdown; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="examintel-report.md"'},
    )
