"""Persistence for the ExamIntel Agents section.

ExamIntel owns a small set of `ei_*` tables inside the app's existing database
(SQLite locally, Postgres on Render via DATABASE_URL). Every query is
user-scoped: a workspace, document, forecast or question belonging to another
account is indistinguishable from one that does not exist.

Rows use TEXT ids and application-generated UTC timestamps so the same code
runs unchanged on both backends. JSON columns are plain TEXT; callers use the
`loads`/`dumps` helpers instead of backend-specific JSON operators.
"""

import json
import os
import sys
import uuid
from datetime import datetime, timezone

if os.path.dirname(os.path.dirname(os.path.abspath(__file__))) not in sys.path:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db  # noqa: E402


def new_id():
    return uuid.uuid4().hex


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def dumps(value):
    if isinstance(value, str):
        return value
    return json.dumps(value if value is not None else [], ensure_ascii=False, separators=(",", ":"))


def loads(value, default=None):
    if not value:
        return [] if default is None else default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return [] if default is None else default


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------

_TABLES = (
    """CREATE TABLE IF NOT EXISTS ei_workspaces (
        id           TEXT PRIMARY KEY,
        user_id      TEXT NOT NULL,
        title        TEXT NOT NULL,
        code         TEXT DEFAULT '',
        institution  TEXT DEFAULT '',
        department   TEXT DEFAULT '',
        programme    TEXT DEFAULT '',
        academic_year TEXT DEFAULT '',
        semester     TEXT DEFAULT '',
        lecturer     TEXT DEFAULT '',
        description  TEXT DEFAULT '',
        objectives   TEXT DEFAULT '',
        exam_structure TEXT DEFAULT '',
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS ei_documents (
        id           TEXT PRIMARY KEY,
        user_id      TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        filename     TEXT NOT NULL,
        kind         TEXT NOT NULL DEFAULT 'other',
        mime         TEXT DEFAULT '',
        size_bytes   INTEGER DEFAULT 0,
        sha256       TEXT DEFAULT '',
        text_content TEXT DEFAULT '',
        status       TEXT NOT NULL DEFAULT 'ready',
        error        TEXT DEFAULT '',
        meta         TEXT DEFAULT '{}',
        created_at   TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS ei_topics (
        id            TEXT PRIMARY KEY,
        user_id       TEXT NOT NULL,
        workspace_id  TEXT NOT NULL,
        name          TEXT NOT NULL,
        description   TEXT DEFAULT '',
        source_count  INTEGER DEFAULT 0,
        lecture_count INTEGER DEFAULT 0,
        exam_count    INTEGER DEFAULT 0,
        objectives    TEXT DEFAULT '',
        prerequisites TEXT DEFAULT '',
        confidence    REAL DEFAULT 0,
        created_at    TEXT NOT NULL,
        UNIQUE(workspace_id, name)
    )""",
    """CREATE TABLE IF NOT EXISTS ei_exam_questions (
        id           TEXT PRIMARY KEY,
        user_id      TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        document_id  TEXT DEFAULT '',
        exam_year    TEXT DEFAULT '',
        section      TEXT DEFAULT '',
        number       TEXT DEFAULT '',
        prompt       TEXT NOT NULL,
        marks        REAL DEFAULT 0,
        topic_id     TEXT DEFAULT '',
        category     TEXT DEFAULT '',
        bloom        TEXT DEFAULT '',
        confidence   REAL DEFAULT 0,
        review_status TEXT NOT NULL DEFAULT 'unreviewed',
        created_at   TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS ei_evidence (
        id           TEXT PRIMARY KEY,
        user_id      TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        topic_id     TEXT NOT NULL,
        kind         TEXT NOT NULL,
        document_id  TEXT DEFAULT '',
        detail       TEXT DEFAULT '',
        exam_year    TEXT DEFAULT '',
        created_at   TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS ei_forecasts (
        id            TEXT PRIMARY KEY,
        user_id       TEXT NOT NULL,
        workspace_id  TEXT NOT NULL,
        model_version TEXT NOT NULL,
        summary       TEXT DEFAULT '',
        papers        INTEGER DEFAULT 0,
        lectures      INTEGER DEFAULT 0,
        limitations   TEXT DEFAULT '',
        created_at    TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS ei_forecast_items (
        id           TEXT PRIMARY KEY,
        user_id      TEXT NOT NULL,
        forecast_id  TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        topic_id     TEXT NOT NULL,
        topic_name   TEXT NOT NULL,
        score        REAL DEFAULT 0,
        priority     TEXT DEFAULT '',
        confidence   TEXT DEFAULT '',
        evidence     TEXT DEFAULT '',
        reasoning    TEXT DEFAULT '',
        focus        TEXT DEFAULT '',
        rank         INTEGER DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS ei_questions (
        id           TEXT PRIMARY KEY,
        user_id      TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        topic_id     TEXT DEFAULT '',
        topic_name   TEXT DEFAULT '',
        prompt       TEXT NOT NULL,
        qtype        TEXT NOT NULL DEFAULT 'short',
        difficulty   TEXT DEFAULT 'medium',
        marks        REAL DEFAULT 0,
        time_minutes INTEGER DEFAULT 0,
        objective    TEXT DEFAULT '',
        sources      TEXT DEFAULT '',
        model_answer TEXT DEFAULT '',
        rubric       TEXT DEFAULT '',
        explanation  TEXT DEFAULT '',
        created_at   TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS ei_attempts (
        id           TEXT PRIMARY KEY,
        user_id      TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        question_id  TEXT NOT NULL,
        answer       TEXT DEFAULT '',
        score        REAL DEFAULT 0,
        max_score    REAL DEFAULT 0,
        feedback     TEXT DEFAULT '',
        created_at   TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS ei_plans (
        id           TEXT PRIMARY KEY,
        user_id      TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        exam_date    TEXT DEFAULT '',
        hours        REAL DEFAULT 0,
        items        TEXT DEFAULT '',
        created_at   TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS ei_jobs (
        id           TEXT PRIMARY KEY,
        user_id      TEXT NOT NULL,
        workspace_id TEXT DEFAULT '',
        kind         TEXT NOT NULL,
        status       TEXT NOT NULL DEFAULT 'queued',
        progress     INTEGER DEFAULT 0,
        error        TEXT DEFAULT '',
        payload      TEXT DEFAULT '{}',
        result       TEXT DEFAULT '{}',
        created_at   TEXT NOT NULL,
        finished_at  TEXT DEFAULT ''
    )""",
)

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_ei_ws_user ON ei_workspaces (user_id)",
    "CREATE INDEX IF NOT EXISTS idx_ei_doc_ws ON ei_documents (workspace_id)",
    "CREATE INDEX IF NOT EXISTS idx_ei_topic_ws ON ei_topics (workspace_id)",
    "CREATE INDEX IF NOT EXISTS idx_ei_q_ws ON ei_exam_questions (workspace_id)",
    "CREATE INDEX IF NOT EXISTS idx_ei_ev_topic ON ei_evidence (topic_id)",
    "CREATE INDEX IF NOT EXISTS idx_ei_fc_ws ON ei_forecasts (workspace_id)",
    "CREATE INDEX IF NOT EXISTS idx_ei_fi_fc ON ei_forecast_items (forecast_id)",
    "CREATE INDEX IF NOT EXISTS idx_ei_gq_ws ON ei_questions (workspace_id)",
    "CREATE INDEX IF NOT EXISTS idx_ei_at_q ON ei_attempts (question_id)",
    "CREATE INDEX IF NOT EXISTS idx_ei_job_status ON ei_jobs (status)",
)

_initialized = False


def init_tables():
    """Create ExamIntel tables. Safe to call repeatedly."""
    global _initialized
    if _initialized:
        return
    conn = db.connect()
    try:
        for statement in _TABLES + _INDEXES:
            conn.execute(statement)
        conn.commit()
        _initialized = True
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# tiny query helpers
# ---------------------------------------------------------------------------

def _query(sql, params=(), one=False):
    conn = db.connect()
    try:
        cur = conn.execute(sql, params)
        rows = cur.fetchall()
        return ([dict(r) for r in rows] if not one else (dict(rows[0]) if rows else None))
    finally:
        conn.close()


def _write(sql, params=()):
    conn = db.connect()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# workspaces
# ---------------------------------------------------------------------------

_WORKSPACE_FIELDS = (
    "title", "code", "institution", "department", "programme", "academic_year",
    "semester", "lecturer", "description", "objectives", "exam_structure",
)


def list_workspaces(user_id):
    return _query(
        "SELECT * FROM ei_workspaces WHERE user_id = ? ORDER BY updated_at DESC",
        (user_id,),
    )


def get_workspace(user_id, workspace_id):
    return _query(
        "SELECT * FROM ei_workspaces WHERE id = ? AND user_id = ?",
        (workspace_id, user_id), one=True,
    )


def create_workspace(user_id, values):
    wid = new_id()
    stamp = now()
    cols = ["id", "user_id", "created_at", "updated_at"] + list(_WORKSPACE_FIELDS)
    vals = [wid, user_id, stamp, stamp] + [str(values.get(k) or "") for k in _WORKSPACE_FIELDS]
    marks = ",".join("?" for _ in cols)
    _write(
        f"INSERT INTO ei_workspaces ({','.join(cols)}) VALUES ({marks})",
        tuple(vals),
    )
    return get_workspace(user_id, wid)


def update_workspace(user_id, workspace_id, values):
    if not get_workspace(user_id, workspace_id):
        return None
    sets = ",".join(f"{k} = ?" for k in _WORKSPACE_FIELDS)
    _write(
        f"UPDATE ei_workspaces SET {sets}, updated_at = ? WHERE id = ? AND user_id = ?",
        tuple([str(values.get(k) or "") for k in _WORKSPACE_FIELDS] + [now(), workspace_id, user_id]),
    )
    return get_workspace(user_id, workspace_id)


def delete_workspace(user_id, workspace_id):
    if not get_workspace(user_id, workspace_id):
        return False
    for table in (
        "ei_documents", "ei_topics", "ei_exam_questions", "ei_evidence",
        "ei_forecasts", "ei_forecast_items", "ei_questions", "ei_attempts",
        "ei_plans", "ei_jobs",
    ):
        _write(f"DELETE FROM {table} WHERE user_id = ? AND workspace_id = ?", (user_id, workspace_id))
    _write("DELETE FROM ei_workspaces WHERE id = ? AND user_id = ?", (workspace_id, user_id))
    return True


# ---------------------------------------------------------------------------
# documents
# ---------------------------------------------------------------------------

def add_document(user_id, workspace_id, values):
    did = new_id()
    _write(
        "INSERT INTO ei_documents "
        "(id,user_id,workspace_id,filename,kind,mime,size_bytes,sha256,text_content,status,error,meta,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            did, user_id, workspace_id, values.get("filename", ""), values.get("kind", "other"),
            values.get("mime", ""), int(values.get("size_bytes") or 0), values.get("sha256", ""),
            values.get("text_content", ""), values.get("status", "ready"), values.get("error", ""),
            dumps(values.get("meta") or {}), now(),
        ),
    )
    return get_document(user_id, did)


def get_document(user_id, document_id):
    return _query(
        "SELECT * FROM ei_documents WHERE id = ? AND user_id = ?",
        (document_id, user_id), one=True,
    )


def list_documents(user_id, workspace_id, kind=None):
    sql = "SELECT * FROM ei_documents WHERE user_id = ? AND workspace_id = ?"
    params = [user_id, workspace_id]
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    sql += " ORDER BY created_at DESC"
    return _query(sql, tuple(params))


def update_document(user_id, document_id, updates):
    allowed = {"filename", "kind", "status", "error", "text_content", "meta"}
    pairs = []
    vals = []
    for key, value in updates.items():
        if key in allowed:
            pairs.append(f"{key} = ?")
            vals.append(dumps(value) if key == "meta" else value)
    if not pairs:
        return get_document(user_id, document_id)
    vals.extend([document_id, user_id])
    _write(f"UPDATE ei_documents SET {','.join(pairs)} WHERE id = ? AND user_id = ?", tuple(vals))
    return get_document(user_id, document_id)


def delete_document(user_id, document_id):
    # Permanently delete the document, its extracted text, and every question
    # or evidence row sourced from it so nothing is left orphaned in the DB.
    _write("DELETE FROM ei_exam_questions WHERE document_id = ? AND user_id = ?",
           (document_id, user_id))
    _write("DELETE FROM ei_evidence WHERE document_id = ? AND user_id = ?",
           (document_id, user_id))
    _write("DELETE FROM ei_documents WHERE id = ? AND user_id = ?", (document_id, user_id))


# ---------------------------------------------------------------------------
# topics, exam questions and evidence
# ---------------------------------------------------------------------------

def clear_analysis(user_id, workspace_id):
    for table in ("ei_topics", "ei_exam_questions", "ei_evidence"):
        _write(f"DELETE FROM {table} WHERE user_id = ? AND workspace_id = ?", (user_id, workspace_id))


def add_topic(user_id, workspace_id, values):
    tid = new_id()
    _write(
        "INSERT INTO ei_topics "
        "(id,user_id,workspace_id,name,description,source_count,lecture_count,exam_count,objectives,prerequisites,confidence,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(workspace_id, name) DO UPDATE SET "
        "description=excluded.description, source_count=excluded.source_count, "
        "lecture_count=excluded.lecture_count, exam_count=excluded.exam_count, "
        "objectives=excluded.objectives, prerequisites=excluded.prerequisites, "
        "confidence=excluded.confidence",
        (
            tid, user_id, workspace_id, values.get("name", ""), values.get("description", ""),
            int(values.get("source_count") or 0), int(values.get("lecture_count") or 0),
            int(values.get("exam_count") or 0), dumps(values.get("objectives") or []),
            dumps(values.get("prerequisites") or []), float(values.get("confidence") or 0), now(),
        ),
    )
    row = _query(
        "SELECT * FROM ei_topics WHERE workspace_id = ? AND name = ?",
        (workspace_id, values.get("name", "")), one=True,
    )
    return row


def list_topics(user_id, workspace_id):
    return _query(
        "SELECT * FROM ei_topics WHERE user_id = ? AND workspace_id = ? "
        "ORDER BY source_count DESC, name ASC",
        (user_id, workspace_id),
    )


def update_topic(user_id, topic_id, updates):
    allowed = {"description", "prerequisites", "objectives"}
    pairs = []
    vals = []
    for key, value in updates.items():
        if key in allowed:
            pairs.append(f"{key} = ?")
            vals.append(dumps(value) if key in ("prerequisites", "objectives") else value)
    if not pairs:
        return get_topic(user_id, topic_id)
    vals.extend([topic_id, user_id])
    _write(f"UPDATE ei_topics SET {','.join(pairs)} WHERE id = ? AND user_id = ?", tuple(vals))
    return get_topic(user_id, topic_id)


def get_topic(user_id, topic_id):
    return _query("SELECT * FROM ei_topics WHERE id = ? AND user_id = ?", (topic_id, user_id), one=True)


def add_exam_question(user_id, workspace_id, values):
    qid = new_id()
    _write(
        "INSERT INTO ei_exam_questions "
        "(id,user_id,workspace_id,document_id,exam_year,section,number,prompt,marks,topic_id,category,bloom,confidence,review_status,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            qid, user_id, workspace_id, values.get("document_id", ""), values.get("exam_year", ""),
            values.get("section", ""), values.get("number", ""), values.get("prompt", ""),
            float(values.get("marks") or 0), values.get("topic_id", ""), values.get("category", ""),
            values.get("bloom", ""), float(values.get("confidence") or 0),
            values.get("review_status", "unreviewed"), now(),
        ),
    )
    return qid


def list_exam_questions(user_id, workspace_id, topic_id=None, year=None, category=None):
    sql = "SELECT * FROM ei_exam_questions WHERE user_id = ? AND workspace_id = ?"
    params = [user_id, workspace_id]
    if topic_id:
        sql += " AND topic_id = ?"
        params.append(topic_id)
    if year:
        sql += " AND exam_year = ?"
        params.append(year)
    if category:
        sql += " AND category = ?"
        params.append(category)
    sql += " ORDER BY exam_year DESC, document_id, number"
    return _query(sql, tuple(params))


def get_exam_question(user_id, question_id):
    return _query(
        "SELECT * FROM ei_exam_questions WHERE id = ? AND user_id = ?",
        (question_id, user_id), one=True,
    )


def update_exam_question(user_id, question_id, updates):
    allowed = {"topic_id", "category", "bloom", "review_status", "marks"}
    pairs = [f"{k} = ?" for k in updates if k in allowed]
    if not pairs:
        return False
    vals = [updates[k] for k in updates if k in allowed] + [question_id, user_id]
    _write(f"UPDATE ei_exam_questions SET {','.join(pairs)} WHERE id = ? AND user_id = ?", tuple(vals))
    return True


def add_evidence(user_id, workspace_id, topic_id, kind, detail, document_id="", exam_year=""):
    _write(
        "INSERT INTO ei_evidence (id,user_id,workspace_id,topic_id,kind,document_id,detail,exam_year,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (new_id(), user_id, workspace_id, topic_id, kind, document_id, detail, exam_year, now()),
    )


def list_evidence(user_id, topic_id):
    return _query(
        "SELECT * FROM ei_evidence WHERE user_id = ? AND topic_id = ? ORDER BY created_at DESC",
        (user_id, topic_id),
    )


# ---------------------------------------------------------------------------
# forecasts
# ---------------------------------------------------------------------------

def add_forecast(user_id, workspace_id, values, items):
    fid = new_id()
    _write(
        "INSERT INTO ei_forecasts (id,user_id,workspace_id,model_version,summary,papers,lectures,limitations,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (
            fid, user_id, workspace_id, values.get("model_version", ""), values.get("summary", ""),
            int(values.get("papers") or 0), int(values.get("lectures") or 0),
            dumps(values.get("limitations") or []), now(),
        ),
    )
    for item in sorted(items, key=lambda x: x.get("rank", 0)):
        _write(
            "INSERT INTO ei_forecast_items "
            "(id,user_id,forecast_id,workspace_id,topic_id,topic_name,score,priority,confidence,evidence,reasoning,focus,rank) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                new_id(), user_id, fid, workspace_id, item.get("topic_id", ""),
                item.get("topic_name", ""), float(item.get("score") or 0),
                item.get("priority", ""), item.get("confidence", ""),
                dumps(item.get("evidence") or []), item.get("reasoning", ""),
                item.get("focus", ""), int(item.get("rank") or 0),
            ),
        )
    return get_forecast(user_id, fid)


def get_forecast(user_id, forecast_id):
    return _query(
        "SELECT * FROM ei_forecasts WHERE id = ? AND user_id = ?", (forecast_id, user_id), one=True
    )


def list_forecasts(user_id, workspace_id):
    return _query(
        "SELECT * FROM ei_forecasts WHERE user_id = ? AND workspace_id = ? "
        "ORDER BY created_at DESC LIMIT 20",
        (user_id, workspace_id),
    )


def list_forecast_items(user_id, forecast_id):
    return _query(
        "SELECT * FROM ei_forecast_items WHERE user_id = ? AND forecast_id = ? ORDER BY rank ASC",
        (user_id, forecast_id),
    )


def latest_forecast(user_id, workspace_id):
    return _query(
        "SELECT * FROM ei_forecasts WHERE user_id = ? AND workspace_id = ? "
        "ORDER BY created_at DESC LIMIT 1",
        (user_id, workspace_id), one=True,
    )


# ---------------------------------------------------------------------------
# generated questions, attempts and revision plans
# ---------------------------------------------------------------------------

def clear_generated(user_id, workspace_id):
    _write("DELETE FROM ei_questions WHERE user_id = ? AND workspace_id = ?", (user_id, workspace_id))


def add_generated_question(user_id, workspace_id, values):
    qid = new_id()
    _write(
        "INSERT INTO ei_questions "
        "(id,user_id,workspace_id,topic_id,topic_name,prompt,qtype,difficulty,marks,time_minutes,objective,sources,model_answer,rubric,explanation,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            qid, user_id, workspace_id, values.get("topic_id", ""), values.get("topic_name", ""),
            values.get("prompt", ""), values.get("qtype", "short"), values.get("difficulty", "medium"),
            float(values.get("marks") or 0), int(values.get("time_minutes") or 0),
            values.get("objective", ""), dumps(values.get("sources") or []),
            values.get("model_answer", ""), dumps(values.get("rubric") or []),
            values.get("explanation", ""), now(),
        ),
    )
    return qid


def list_generated(user_id, workspace_id):
    return _query(
        "SELECT * FROM ei_questions WHERE user_id = ? AND workspace_id = ? ORDER BY created_at DESC",
        (user_id, workspace_id),
    )


def get_generated(user_id, question_id):
    return _query("SELECT * FROM ei_questions WHERE id = ? AND user_id = ?", (question_id, user_id), one=True)


def add_attempt(user_id, workspace_id, question_id, answer, score, max_score, feedback):
    aid = new_id()
    _write(
        "INSERT INTO ei_attempts (id,user_id,workspace_id,question_id,answer,score,max_score,feedback,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (aid, user_id, workspace_id, question_id, answer, float(score), float(max_score), dumps(feedback), now()),
    )
    return aid


def list_attempts(user_id, workspace_id=None, question_id=None):
    sql = "SELECT * FROM ei_attempts WHERE user_id = ?"
    params = [user_id]
    if workspace_id:
        sql += " AND workspace_id = ?"
        params.append(workspace_id)
    if question_id:
        sql += " AND question_id = ?"
        params.append(question_id)
    sql += " ORDER BY created_at DESC"
    return _query(sql, tuple(params))


def add_plan(user_id, workspace_id, exam_date, hours, items):
    pid = new_id()
    _write(
        "INSERT INTO ei_plans (id,user_id,workspace_id,exam_date,hours,items,created_at) VALUES (?,?,?,?,?,?,?)",
        (pid, user_id, workspace_id, exam_date, float(hours), dumps(items), now()),
    )
    return get_plan(user_id, pid)


def get_plan(user_id, plan_id):
    return _query("SELECT * FROM ei_plans WHERE id = ? AND user_id = ?", (plan_id, user_id), one=True)


def list_plans(user_id, workspace_id):
    return _query(
        "SELECT * FROM ei_plans WHERE user_id = ? AND workspace_id = ? ORDER BY created_at DESC LIMIT 10",
        (user_id, workspace_id),
    )


def set_plan_items(user_id, plan_id, items):
    _write("UPDATE ei_plans SET items = ? WHERE id = ? AND user_id = ?",
           (dumps(items), plan_id, user_id))
    return get_plan(user_id, plan_id)


# ---------------------------------------------------------------------------
# background jobs
# ---------------------------------------------------------------------------

def add_job(user_id, workspace_id, kind, payload=None):
    jid = new_id()
    _write(
        "INSERT INTO ei_jobs (id,user_id,workspace_id,kind,status,progress,payload,created_at) VALUES (?,?,?,?,?,?,?,?)",
        (jid, user_id, workspace_id, kind, "queued", 0, dumps(payload or {}), now()),
    )
    return get_job(user_id, jid)


def get_job(user_id, job_id):
    return _query("SELECT * FROM ei_jobs WHERE id = ? AND user_id = ?", (job_id, user_id), one=True)


def claim_job():
    """Atomically claim one queued job for the in-process worker."""
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT id FROM ei_jobs WHERE status = 'queued' ORDER BY created_at LIMIT 1"
        ).fetchone()
        if not row:
            return None
        cur = conn.execute(
            "UPDATE ei_jobs SET status = 'running', progress = 5 WHERE id = ? AND status = 'queued'",
            (row["id"],),
        )
        conn.commit()
        if getattr(cur, "rowcount", 1) < 1:
            return None
        job = dict(conn.execute("SELECT * FROM ei_jobs WHERE id = ?", (row["id"],)).fetchone())
        return job
    finally:
        conn.close()


def update_job(job_id, status, progress=None, error="", result=None):
    pairs = ["status = ?"]
    vals = [status]
    if progress is not None:
        pairs.append("progress = ?")
        vals.append(int(progress))
    if error:
        pairs.append("error = ?")
        vals.append(str(error)[:900])
    if result is not None:
        pairs.append("result = ?")
        vals.append(dumps(result))
    if status in ("done", "error"):
        pairs.append("finished_at = ?")
        vals.append(now())
    vals.append(job_id)
    _write(f"UPDATE ei_jobs SET {','.join(pairs)} WHERE id = ?", tuple(vals))


def list_jobs(user_id, workspace_id=None, limit=10):
    sql = "SELECT * FROM ei_jobs WHERE user_id = ?"
    params = [user_id]
    if workspace_id:
        sql += " AND workspace_id = ?"
        params.append(workspace_id)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    return _query(sql, tuple(params))


def requeue_stale_jobs(older_than_seconds=900):
    """Return jobs left running by a crashed worker to the queue on restart."""
    conn = db.connect()
    try:
        cutoff = now()
        # ISO timestamps sort chronologically; a simple string compare is enough
        # for the stale-job guard because all stamps come from now().
        rows = conn.execute(
            "SELECT id FROM ei_jobs WHERE status = 'running'"
        ).fetchall()
        stale = [r["id"] for r in rows if (datetime.now(timezone.utc) -
                 datetime.fromisoformat(conn.execute(
                     "SELECT created_at FROM ei_jobs WHERE id = ?", (r["id"],)
                 ).fetchone()["created_at"])).total_seconds() > older_than_seconds]
        for jid in stale:
            conn.execute("UPDATE ei_jobs SET status = 'queued', progress = 0 WHERE id = ?", (jid,))
        conn.commit()
        return len(stale)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# export support
# ---------------------------------------------------------------------------

def workspace_snapshot(user_id, workspace_id):
    """Everything needed for a user-facing report / data export."""
    return {
        "workspace": get_workspace(user_id, workspace_id),
        "documents": list_documents(user_id, workspace_id),
        "topics": list_topics(user_id, workspace_id),
        "questions": list_exam_questions(user_id, workspace_id),
        "forecasts": [
            {**f, "items": list_forecast_items(user_id, f["id"])}
            for f in list_forecasts(user_id, workspace_id)
        ],
        "generated_questions": list_generated(user_id, workspace_id),
        "attempts": list_attempts(user_id, workspace_id=workspace_id),
        "plans": list_plans(user_id, workspace_id),
    }
