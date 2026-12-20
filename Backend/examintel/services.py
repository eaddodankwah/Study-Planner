"""Orchestration for ExamIntel jobs and user actions.

Routes stay thin: they validate input, queue or call a service, then redirect.
Services own the multi-step reads/writes and keep every operation scoped to the
signed-in user's workspace.
"""

from . import ai, analysis, config, repository as repo


def _workspace_or_none(user_id, workspace_id):
    return repo.get_workspace(user_id, workspace_id)


def run_analysis(user_id, workspace_id, job_id, use_ai=True):
    """Deterministic extraction + optional AI interpretation."""
    repo.update_job(job_id, "running", 15)
    workspace = _workspace_or_none(user_id, workspace_id)
    if not workspace:
        repo.update_job(job_id, "error", error="Workspace not found.")
        return None
    docs = repo.list_documents(user_id, workspace_id)
    if not docs or not any((d.get("text_content") or "").strip() for d in docs):
        repo.update_job(job_id, "error", error="No readable document text yet. Upload a text-based file first.")
        return None

    result = analysis.analyse(docs, workspace.get("objectives", ""))
    repo.update_job(job_id, "running", 45)

    repo.clear_analysis(user_id, workspace_id)
    topic_ids = {}
    for topic in result["topics"]:
        row = repo.add_topic(user_id, workspace_id, topic)
        topic_ids[topic["key"]] = row["id"]
    for question in result["questions"]:
        question["topic_id"] = topic_ids.get(question.get("topic_key", ""), "")
        repo.add_exam_question(user_id, workspace_id, question)
    for evidence in result["evidence"]:
        repo.add_evidence(
            user_id, workspace_id, topic_ids.get(evidence["topic_key"], ""),
            evidence["kind"], evidence["detail"], evidence["document_id"], evidence["exam_year"],
        )
    repo.update_job(job_id, "running", 75)

    ai_note = ""
    if use_ai and ai.availability(user_id)["available"]:
        snippet = "\n".join((d.get("text_content") or "")[:2500] for d in docs[:4])
        enriched, error = ai.enrich_topics(user_id, result["topics"], snippet, workspace)
        if enriched:
            for topic in result["topics"]:
                extra = enriched.get(topic["key"].lower()) or {}
                updates = {}
                if extra.get("description") and not topic.get("description"):
                    updates["description"] = str(extra["description"])[:600]
                prereqs = [str(p) for p in (extra.get("prerequisites") or [])][:4]
                if prereqs:
                    updates["prerequisites"] = prereqs
                if updates:
                    repo.update_topic(user_id, topic_ids[topic["key"]], updates)
            ai_note = " AI interpretation was added to topic descriptions."
        elif error:
            ai_note = f" AI interpretation was skipped: {error}"

    summary = {
        "topics": len(result["topics"]), "questions": len(result["questions"]),
        "papers": result["papers"], "ai_note": ai_note,
    }
    repo.update_job(job_id, "done", 100, result=summary)
    return summary


def run_forecast(user_id, workspace_id, job_id):
    """Generate a fresh, evidence-traceable forecast run."""
    repo.update_job(job_id, "running", 20)
    workspace = _workspace_or_none(user_id, workspace_id)
    if not workspace:
        repo.update_job(job_id, "error", error="Workspace not found.")
        return None
    topics = repo.list_topics(user_id, workspace_id)
    if not topics:
        repo.update_job(job_id, "error", error="Analyse your documents before creating a forecast.")
        return None
    questions = repo.list_exam_questions(user_id, workspace_id)
    docs = repo.list_documents(user_id, workspace_id)
    # Persisted topics carry names, not the in-memory `key`/`tokens` used by the
    # analyser. Rebuild those two fields from the stored name so the forecast
    # works identically whether it runs right after analysis or days later.
    analysis_topics = []
    for topic in topics:
        key = topic["name"].strip().lower()
        analysis_topics.append({
            **topic, "key": key,
            "tokens": sorted(set(analysis.words(topic["name"])) | {key}),
        })
    items = analysis.forecast(analysis_topics, questions, docs, workspace.get("objectives", ""))
    topic_ids = {t["name"]: t["id"] for t in topics}
    for item in items:
        item["topic_id"] = topic_ids.get(item["topic_name"], "")

    repo.update_job(job_id, "running", 70)
    forecast = repo.add_forecast(
        user_id, workspace_id, {
            "model_version": config.BRAND["model_version"],
            "summary": f"Ranked {len(items)} topic(s) from "
                       f"{len({q['document_id'] for q in questions if q['document_id']})} extracted question source(s).",
            "papers": len({d["id"] for d in docs if d.get("kind") == "past_exam"}),
            "lectures": len({d["id"] for d in docs if d.get("kind") == "lecture"}),
            "limitations": config.LIMITATIONS,
        },
        items,
    )
    repo.update_job(job_id, "done", 100, result={"forecast_id": forecast["id"], "topics": len(items)})
    return forecast


def run_generation(user_id, workspace_id, job_id, options):
    """Generate practice questions; requires a configured AI provider."""
    repo.update_job(job_id, "running", 20)
    workspace = _workspace_or_none(user_id, workspace_id)
    if not workspace:
        repo.update_job(job_id, "error", error="Workspace not found.")
        return None
    available = ai.availability(user_id)
    if not available["available"]:
        repo.update_job(job_id, "error", error=available["reason"])
        return None

    forecast = repo.latest_forecast(user_id, workspace_id)
    items = repo.list_forecast_items(user_id, forecast["id"]) if forecast else []
    count = int(options.get("count") or 5)
    count = max(1, min(10, count))
    difficulty = options.get("difficulty") or "medium"
    qtype = options.get("qtype") or "mixed"
    if qtype == "mixed":
        topics = [i["topic_name"] for i in items] or [t["name"] for t in repo.list_topics(user_id, workspace_id)]
    else:
        topics = [options.get("topic") or ""] if options.get("topic") else [
            i["topic_name"] for i in items
        ]
    topics = [t for t in topics if t][:count]
    if not topics:
        repo.update_job(job_id, "error", error="Add topics or run a forecast first.")
        return None

    questions = repo.list_exam_questions(user_id, workspace_id)
    docs = repo.list_documents(user_id, workspace_id)
    pattern = analysis.lecturer_patterns(questions, docs)
    hint = ""
    if pattern.get("available"):
        hint = "Common categories: " + ", ".join(f"{k} ({v})" for k, v in pattern["categories"])
    sources = "\n".join((d.get("text_content") or "")[:3000] for d in docs[:4])

    repo.update_job(job_id, "running", 55)
    generated, error = ai.generate_questions(
        user_id, workspace, topics, hint, count, difficulty, sources
    )
    if error:
        repo.update_job(job_id, "error", error=error)
        return None
    if not generated:
        repo.update_job(job_id, "error", error="The AI provider returned no usable questions. Try again.")
        return None

    topic_ids = {t["name"]: t["id"] for t in repo.list_topics(user_id, workspace_id)}
    repo.clear_generated(user_id, workspace_id)
    for entry in generated:
        entry["topic_id"] = topic_ids.get(entry.get("topic_name", ""), "")
        entry["sources"] = [d["filename"] for d in docs[:3] if d.get("filename")]
        repo.add_generated_question(user_id, workspace_id, entry)
    repo.update_job(job_id, "done", 100, result={"questions": len(generated)})
    return {"questions": len(generated)}


def evaluate_answer(user_id, workspace_id, question, answer, use_ai=True):
    """Deterministic mark first; AI may explain, never override the mark."""
    feedback = analysis.grade_answer(question, answer)
    if use_ai and ai.availability(user_id)["available"]:
        feedback = ai.critique_answer(user_id, question, answer, feedback)
    repo.add_attempt(
        user_id, workspace_id, question["id"], answer,
        feedback["score"], feedback["max_score"], feedback,
    )
    return feedback


def make_revision_plan(user_id, workspace_id, exam_date, hours, confidence_map):
    items = []
    forecast = repo.latest_forecast(user_id, workspace_id)
    if forecast:
        items = repo.list_forecast_items(user_id, forecast["id"])
    if not items:
        for topic in repo.list_topics(user_id, workspace_id):
            items.append({
                "topic_name": topic["name"], "score": 0.4, "priority": "Consider",
                "focus": "Review the topic summary and worked examples.",
            })
    attempts = repo.list_attempts(user_id, workspace_id=workspace_id)
    for attempt in attempts:
        question = repo.get_generated(user_id, attempt["question_id"])
        if question:
            attempt["topic_name"] = question.get("topic_name", "")
    plan_items = analysis.build_plan(items, attempts, confidence_map or {}, exam_date, hours)
    if not plan_items:
        return None
    return repo.add_plan(user_id, workspace_id, exam_date, hours, plan_items)
