"""HTML page routes for the ExamIntel Agents section.

Every route is session-gated and workspace-scoped. Forms post back to these
routes and redirect with a flash message, so navigation works without JS and
server-side validation remains the single source of truth. Long-running jobs
are queued and their pages poll the small JSON API in routes_api.py.
"""

import hashlib
import os
import sys
from functools import wraps

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for

if os.path.dirname(os.path.dirname(os.path.abspath(__file__))) not in sys.path:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db  # noqa: E402

from . import ai, analysis, config, ingest, repository as repo, services  # noqa: E402

examintel_pages = Blueprint("examintel", __name__)


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            return redirect(url_for("welcome"))
        return view(*args, **kwargs)

    return wrapped


def _uid():
    return session["user_id"]


def _base(**extra):
    uid = _uid()
    context = {
        "user": db.get_user(uid) or {},
        "active_nav": "agents",
        "brand": config.BRAND,
        "ai_status": ai.availability(uid),
    }
    context.update(extra)
    return context


def _workspace_or_404(workspace_id):
    workspace = repo.get_workspace(_uid(), workspace_id)
    if not workspace:
        abort(404)
    return workspace


def _question_or_404(question_id):
    question = repo.get_generated(_uid(), question_id)
    if not question:
        abort(404)
    return question


# ---------------------------------------------------------------------------
# overview and workspaces
# ---------------------------------------------------------------------------

@examintel_pages.get("/agents")
@login_required
def home():
    uid = _uid()
    workspaces = repo.list_workspaces(uid)
    jobs = repo.list_jobs(uid, limit=5)
    totals = {
        "workspaces": len(workspaces),
        "documents": sum(
            len(repo.list_documents(uid, w["id"])) for w in workspaces
        ),
        "forecasts": sum(len(repo.list_forecasts(uid, w["id"])) for w in workspaces),
    }
    return render_template(
        "examintel/home.html",
        **_base(workspaces=workspaces, jobs=jobs, totals=totals, limitations=config.LIMITATIONS),
    )


@examintel_pages.route("/agents/workspaces", methods=["GET", "POST"])
@login_required
def workspaces():
    if request.method == "POST":
        values = {k: request.form.get(k, "").strip() for k in (
            "title", "code", "institution", "department", "programme",
            "academic_year", "semester", "lecturer", "description",
            "objectives", "exam_structure",
        )}
        if not values["title"]:
            flash("Give the course workspace a title.", "error")
            return redirect(url_for("examintel.workspaces"))
        repo.create_workspace(_uid(), values)
        db.log_audit(_uid(), "examintel_workspace_create", values["title"][:120])
        flash("Course workspace created. Add study materials to begin.", "success")
        return redirect(url_for("examintel.workspaces"))
    return render_template(
        "examintel/workspaces.html", **_base(workspaces=repo.list_workspaces(_uid()))
    )


@examintel_pages.post("/agents/workspace/<workspace_id>/edit")
@login_required
def workspace_edit(workspace_id):
    workspace = _workspace_or_404(workspace_id)
    values = {k: request.form.get(k, "").strip() for k in (
        "title", "code", "institution", "department", "programme",
        "academic_year", "semester", "lecturer", "description",
        "objectives", "exam_structure",
    )}
    if not values["title"]:
        flash("A workspace needs a title.", "error")
        return redirect(url_for("examintel.workspace", workspace_id=workspace_id))
    repo.update_workspace(_uid(), workspace_id, values)
    flash("Workspace details saved.", "success")
    return redirect(url_for("examintel.workspace", workspace_id=workspace_id))


@examintel_pages.post("/agents/workspace/<workspace_id>/delete")
@login_required
def workspace_delete(workspace_id):
    workspace = _workspace_or_404(workspace_id)
    if request.form.get("confirmation", "").strip().upper() not in {"DELETE", workspace["title"].upper()}:
        flash("Type DELETE to confirm workspace removal.", "error")
        return redirect(url_for("examintel.workspace", workspace_id=workspace_id))
    repo.delete_workspace(_uid(), workspace_id)
    db.log_audit(_uid(), "examintel_workspace_delete", workspace_id)
    flash("Workspace and its ExamIntel data were removed.", "success")
    return redirect(url_for("examintel.workspaces"))


@examintel_pages.get("/agents/workspace/<workspace_id>")
@login_required
def workspace(workspace_id):
    ws = _workspace_or_404(workspace_id)
    uid = _uid()
    docs = repo.list_documents(uid, workspace_id)
    topics = repo.list_topics(uid, workspace_id)
    questions = repo.list_exam_questions(uid, workspace_id)
    forecast = repo.latest_forecast(uid, workspace_id)
    forecast_items = repo.list_forecast_items(uid, forecast["id"]) if forecast else []
    return render_template(
        "examintel/workspace.html",
        **_base(
            workspace=ws, documents=docs, topics=topics, questions=questions,
            forecast=forecast, forecast_items=forecast_items[:5], jobs=repo.list_jobs(uid, workspace_id, 4),
        ),
    )


# ---------------------------------------------------------------------------
# documents
# ---------------------------------------------------------------------------

@examintel_pages.route("/agents/workspace/<workspace_id>/documents", methods=["GET", "POST"])
@login_required
def documents(workspace_id):
    ws = _workspace_or_404(workspace_id)
    if request.method == "POST":
        uploaded = request.files.get("file")
        if not uploaded or not uploaded.filename:
            flash("Choose a file to upload.", "error")
            return redirect(url_for("examintel.documents", workspace_id=workspace_id))
        content = uploaded.read()
        error = ingest.validate_upload(uploaded.filename, content)
        if error:
            flash(error, "error")
            return redirect(url_for("examintel.documents", workspace_id=workspace_id))
        digest = hashlib.sha256(content).hexdigest()
        for existing in repo.list_documents(_uid(), workspace_id):
            if existing["sha256"] == digest:
                flash(f"Already uploaded as “{existing['filename']}”.", "info")
                return redirect(url_for("examintel.documents", workspace_id=workspace_id))
        result = ingest.extract(uploaded.filename, content)
        kind = request.form.get("kind") or analysis.detect_kind(uploaded.filename)
        if kind not in config.DOCUMENT_KINDS:
            kind = "other"
        status = "ready" if result["text"].strip() else "no_text"
        repo.add_document(_uid(), workspace_id, {
            "filename": uploaded.filename, "kind": kind,
            "mime": uploaded.mimetype or "", "size_bytes": len(content),
            "sha256": digest, "text_content": result["text"], "status": status,
            "error": result["note"],
            "meta": {"units": result["units"], "unit_label": result["unit_label"]},
        })
        db.log_audit(_uid(), "examintel_document_upload", uploaded.filename[:120])
        if status == "no_text":
            flash(f"Saved, but no readable text was found. {result['note']}", "error")
        else:
            flash("Document added. Run analysis when you are ready.", "success")
        return redirect(url_for("examintel.documents", workspace_id=workspace_id))

    kind = request.args.get("kind", "")
    docs = repo.list_documents(_uid(), workspace_id, kind or None)
    return render_template(
        "examintel/documents.html",
        **_base(
            workspace=ws, documents=docs, kinds=config.DOCUMENT_KINDS,
            active_kind=kind, max_mb=config.MAX_UPLOAD_BYTES // (1024 * 1024),
        ),
    )


@examintel_pages.post("/agents/document/<document_id>/edit")
@login_required
def document_edit(document_id):
    doc = repo.get_document(_uid(), document_id)
    if not doc:
        abort(404)
    updates = {}
    filename = request.form.get("filename", "").strip()
    if filename:
        updates["filename"] = filename[:180]
    kind = request.form.get("kind", "").strip()
    if kind in config.DOCUMENT_KINDS:
        updates["kind"] = kind
    repo.update_document(_uid(), document_id, updates)
    flash("Document updated.", "success")
    return redirect(url_for("examintel.documents", workspace_id=doc["workspace_id"]))


@examintel_pages.post("/agents/document/<document_id>/delete")
@login_required
def document_delete(document_id):
    doc = repo.get_document(_uid(), document_id)
    if not doc:
        abort(404)
    repo.delete_document(_uid(), document_id)
    flash("Document and its extracted data were permanently deleted.", "success")
    return redirect(url_for("examintel.documents", workspace_id=doc["workspace_id"]))


@examintel_pages.get("/agents/document/<document_id>/preview")
@login_required
def document_preview(document_id):
    doc = repo.get_document(_uid(), document_id)
    if not doc:
        abort(404)
    return render_template(
        "examintel/preview.html", **_base(document=doc, workspace_id=doc["workspace_id"])
    )


# ---------------------------------------------------------------------------
# analysis jobs
# ---------------------------------------------------------------------------

@examintel_pages.post("/agents/workspace/<workspace_id>/analyse")
@login_required
def start_analysis(workspace_id):
    _workspace_or_404(workspace_id)
    job = repo.add_job(_uid(), workspace_id, "analysis", {"use_ai": request.form.get("use_ai") != "0"})
    db.log_audit(_uid(), "examintel_analysis_queue", workspace_id)
    flash("Analysis queued. This page updates as the agents work.", "info")
    return redirect(url_for("examintel.analysis", workspace_id=workspace_id, job=job["id"]))


@examintel_pages.get("/agents/workspace/<workspace_id>/analysis")
@login_required
def analysis_page(workspace_id):
    ws = _workspace_or_404(workspace_id)
    uid = _uid()
    topics = repo.list_topics(uid, workspace_id)
    evidence_by_topic = {t["id"]: repo.list_evidence(uid, t["id"]) for t in topics}
    questions = repo.list_exam_questions(uid, workspace_id)
    pattern = analysis.lecturer_patterns(questions, repo.list_documents(uid, workspace_id))
    return render_template(
        "examintel/analysis.html",
        **_base(
            workspace=ws, topics=topics, evidence_by_topic=evidence_by_topic,
            pattern=pattern, job_id=request.args.get("job", ""),
            jobs=repo.list_jobs(uid, workspace_id, 5),
        ),
    )


@examintel_pages.get("/agents/workspace/<workspace_id>/exams")
@login_required
def exams(workspace_id):
    ws = _workspace_or_404(workspace_id)
    uid = _uid()
    topics = repo.list_topics(uid, workspace_id)
    questions = repo.list_exam_questions(
        uid, workspace_id,
        topic_id=request.args.get("topic_id") or None,
        year=request.args.get("year") or None,
        category=request.args.get("category") or None,
    )
    years = sorted({q["exam_year"] for q in repo.list_exam_questions(uid, workspace_id) if q["exam_year"]}, reverse=True)
    recurrence = {}
    for topic in topics:
        topic_questions = [q for q in questions if q["topic_id"] == topic["id"]]
        recurrence[topic["id"]] = {
            "questions": len(topic_questions),
            "papers": len({q["document_id"] for q in topic_questions if q["document_id"]}),
            "years": sorted({q["exam_year"] for q in topic_questions if q["exam_year"]}),
        }
    return render_template(
        "examintel/exams.html",
        **_base(
            workspace=ws, questions=questions, topics=topics, years=years,
            recurrence=recurrence, categories=config.QUESTION_CATEGORIES,
        ),
    )


@examintel_pages.post("/agents/question/<question_id>/review")
@login_required
def question_review(question_id):
    row = repo.get_exam_question(_uid(), question_id)
    if not row:
        abort(404)
    updates = {}
    topic_id = request.form.get("topic_id", "")
    if topic_id:
        updates["topic_id"] = topic_id
    category = request.form.get("category", "")
    if category in config.QUESTION_CATEGORIES:
        updates["category"] = category
        updates["bloom"] = config.BLOOM_LEVELS.get(category, "Understand")
    try:
        updates["marks"] = max(0, min(100, float(request.form.get("marks") or 0)))
    except ValueError:
        pass
    updates["review_status"] = "reviewed"
    repo.update_exam_question(_uid(), question_id, updates)
    flash("Question correction saved.", "success")
    return redirect(url_for("examintel.exams", workspace_id=row["workspace_id"]))


# ---------------------------------------------------------------------------
# forecasting
# ---------------------------------------------------------------------------

@examintel_pages.post("/agents/workspace/<workspace_id>/forecast")
@login_required
def start_forecast(workspace_id):
    _workspace_or_404(workspace_id)
    job = repo.add_job(_uid(), workspace_id, "forecast", {})
    db.log_audit(_uid(), "examintel_forecast_queue", workspace_id)
    flash("Forecast queued.", "info")
    return redirect(url_for("examintel.forecast", workspace_id=workspace_id, job=job["id"]))


@examintel_pages.get("/agents/workspace/<workspace_id>/forecast")
@login_required
def forecast(workspace_id):
    ws = _workspace_or_404(workspace_id)
    uid = _uid()
    runs = repo.list_forecasts(uid, workspace_id)
    selected = repo.get_forecast(uid, request.args.get("run", "")) if request.args.get("run") else (
        runs[0] if runs else None
    )
    items = repo.list_forecast_items(uid, selected["id"]) if selected else []
    priority = request.args.get("priority", "")
    if priority:
        items = [i for i in items if i["priority"] == priority]
    return render_template(
        "examintel/forecast.html",
        **_base(
            workspace=ws, runs=runs, selected=selected, items=items,
            priority=priority, job_id=request.args.get("job", ""),
            limitations=config.LIMITATIONS, weights=config.FORECAST_WEIGHTS,
            model_version=config.BRAND["model_version"],
        ),
    )


@examintel_pages.get("/agents/forecast/<forecast_id>")
@login_required
def forecast_detail(forecast_id):
    row = repo.get_forecast(_uid(), forecast_id)
    if not row:
        abort(404)
    ws = _workspace_or_404(row["workspace_id"])
    items = repo.list_forecast_items(_uid(), forecast_id)
    evidence = {}
    for item in items:
        topic = repo.get_topic(_uid(), item["topic_id"])
        if topic:
            evidence[item["topic_id"]] = repo.list_evidence(_uid(), topic["id"])
    return render_template(
        "examintel/forecast_detail.html",
        **_base(
            workspace=ws, forecast=row, items=items, evidence=evidence,
            limitations=config.LIMITATIONS, weights=config.FORECAST_WEIGHTS,
        ),
    )


# ---------------------------------------------------------------------------
# question generation and practice
# ---------------------------------------------------------------------------

@examintel_pages.route("/agents/workspace/<workspace_id>/questions", methods=["GET", "POST"])
@login_required
def questions(workspace_id):
    ws = _workspace_or_404(workspace_id)
    if request.method == "POST":
        job = repo.add_job(_uid(), workspace_id, "questions", {
            "count": request.form.get("count", "5"),
            "difficulty": request.form.get("difficulty", "medium"),
            "qtype": request.form.get("qtype", "mixed"),
            "topic": request.form.get("topic", ""),
        })
        db.log_audit(_uid(), "examintel_questions_queue", workspace_id)
        flash("Practice questions queued.", "info")
        return redirect(url_for("examintel.questions", workspace_id=workspace_id, job=job["id"]))
    uid = _uid()
    forecast = repo.latest_forecast(uid, workspace_id)
    items = repo.list_forecast_items(uid, forecast["id"])[:8] if forecast else []
    return render_template(
        "examintel/questions.html",
        **_base(
            workspace=ws, questions=repo.list_generated(uid, workspace_id),
            topics=repo.list_topics(uid, workspace_id), priority_topics=items,
            attempts=repo.list_attempts(uid, workspace_id=workspace_id),
            job_id=request.args.get("job", ""),
        ),
    )


@examintel_pages.route("/agents/question/<question_id>", methods=["GET", "POST"])
@login_required
def question_detail(question_id):
    question = _question_or_404(question_id)
    ws = _workspace_or_404(question["workspace_id"])
    feedback = None
    answer = ""
    if request.method == "POST":
        answer = request.form.get("answer", "").strip()[:12000]
        if not answer:
            flash("Write an answer before submitting.", "error")
        else:
            feedback = services.evaluate_answer(
                _uid(), ws["id"], question, answer,
                use_ai=request.form.get("use_ai") != "0",
            )
            db.log_audit(_uid(), "examintel_answer", question_id)
    return render_template(
        "examintel/question_detail.html",
        **_base(
            workspace=ws, question=question, feedback=feedback, answer=answer,
            attempts=repo.list_attempts(_uid(), question_id=question_id),
        ),
    )


# ---------------------------------------------------------------------------
# revision planner and reports
# ---------------------------------------------------------------------------

@examintel_pages.route("/agents/workspace/<workspace_id>/revision", methods=["GET", "POST"])
@login_required
def revision(workspace_id):
    ws = _workspace_or_404(workspace_id)
    uid = _uid()
    if request.method == "POST":
        exam_date = request.form.get("exam_date", "").strip()
        hours = request.form.get("hours", "6")
        try:
            hours_value = max(0.5, min(40.0, float(hours)))
        except ValueError:
            hours_value = 6.0
        confidence = {}
        for topic in repo.list_topics(uid, workspace_id):
            value = request.form.get(f"confidence_{topic['id']}")
            if value in {"understood", "partial", "not_understood"}:
                confidence[topic["name"]] = value
        plan = services.make_revision_plan(uid, workspace_id, exam_date, hours_value, confidence)
        if not plan:
            flash("Add topics or run an analysis before building a revision plan.", "error")
        else:
            flash("Revision schedule created.", "success")
            return redirect(url_for("examintel.revision", workspace_id=workspace_id, plan=plan["id"]))
    selected_id = request.args.get("plan", "")
    plan = repo.get_plan(uid, selected_id) if selected_id else None
    plans = repo.list_plans(uid, workspace_id)
    topics = repo.list_topics(uid, workspace_id)
    return render_template(
        "examintel/revision.html",
        **_base(workspace=ws, plan=plan, plans=plans, topics=topics),
    )


@examintel_pages.post("/agents/plan/<plan_id>/toggle")
@login_required
def plan_toggle(plan_id):
    plan = repo.get_plan(_uid(), plan_id)
    if not plan:
        abort(404)
    index = int(request.form.get("index", "-1"))
    entry = int(request.form.get("entry", "-1"))
    items = repo.loads(plan["items"], [])
    try:
        items[index]["entries"][entry]["done"] = not items[index]["entries"][entry]["done"]
        repo.set_plan_items(_uid(), plan_id, items)
    except (IndexError, KeyError, TypeError):
        flash("That checklist item no longer exists.", "error")
    return redirect(url_for("examintel.revision", workspace_id=plan["workspace_id"], plan=plan_id))


@examintel_pages.get("/agents/workspace/<workspace_id>/reports")
@login_required
def reports(workspace_id):
    ws = _workspace_or_404(workspace_id)
    snapshot = repo.workspace_snapshot(_uid(), workspace_id)
    return render_template(
        "examintel/reports.html",
        **_base(workspace=ws, snapshot=snapshot, limitations=config.LIMITATIONS,
                model_version=config.BRAND["model_version"]),
    )
