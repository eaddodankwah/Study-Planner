"""Entry point for the Study Planner Flask application.

Provides a Sakai-style interface with real authentication:
- /signup   create a new account (stored in SQLite)
- /login    sign in with existing credentials
- /logout   end the session
- /           public welcome landing
- /dashboard   home dashboard (subjects grid + planning panel) - login required
- /about, /task, /progress, /onboarding, /session, /notes - login required
"""

import hmac
import json
import math
import os
import re
import secrets
import time
import uuid

from flask import (
    Flask,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    stream_with_context,
    url_for,
)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename

import collab
import courses as courses_mod
import db
import storage
import google_auth
import google_drive
import planner
import stats
import ai as ai_pkg
import ai_gateway as ai_gateway_pkg
import collaboration as collab_pkg
import stash as stash_pkg
import examintel as examintel_pkg
from ai_gateway.config import is_admin_email

# Ensure tables and any lightweight migrations (e.g. notify_digest) exist.
db.init_db()

# ExamIntel (the Agents section) owns its own ei_* tables in the same DB.
examintel_pkg.init_tables()

# ---------------------------------------------------------------------------
# Login brute-force protection (in-memory, single-process)
# ---------------------------------------------------------------------------
LOGIN_MAX_ATTEMPTS = int(os.environ.get("LOGIN_MAX_ATTEMPTS", "5"))
LOGIN_WINDOW_SECONDS = int(os.environ.get("LOGIN_WINDOW_SECONDS", "300"))
LOGIN_LOCKOUT_SECONDS = int(os.environ.get("LOGIN_LOCKOUT_SECONDS", "300"))
_login_track = {}  # key -> {"fails": [(ts,...)], "locked_until": ts}

# Daily-study-hour target used to frame the availability ring on Home: the
# ring shows the user's stored available_hours out of this goal, with a
# "planned today" read-out from calendar events next to it.
DAILY_AVAILABILITY_GOAL = 6.0


def _login_key(email, ip):
    return f"{email}|{ip}"


def _login_blocked(email, ip):
    rec = _login_track.get(_login_key(email, ip))
    if not rec:
        return False, 0
    now = time.time()
    lock_until = rec.get("locked_until", 0)
    if lock_until > now:
        return True, math.ceil(lock_until - now)
    return False, 0


def _record_login_failure(email, ip):
    key = _login_key(email, ip)
    now = time.time()
    rec = _login_track.get(key, {"fails": [], "locked_until": 0})
    rec["fails"] = [ts for ts in rec["fails"] if now - ts < LOGIN_WINDOW_SECONDS]
    rec["fails"].append(now)
    if len(rec["fails"]) >= LOGIN_MAX_ATTEMPTS:
        rec["locked_until"] = now + LOGIN_LOCKOUT_SECONDS
        rec["fails"] = []
    _login_track[key] = rec
    return rec


def _clear_login_failures(email, ip):
    _login_track.pop(_login_key(email, ip), None)


# Used so a login attempt for a nonexistent account costs the same bcrypt
# work as a real one (keeps user enumeration timing-flat).
_DUMMY_PASSWORD_HASH = generate_password_hash("study-planner-dummy-account")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATABASE_DIR = os.path.join(BASE_DIR, "..", "Database")
# Uploaded bytes go through storage.py (the database by default) because the
# host filesystem is ephemeral on Render. These paths are only the fallback used
# when FILE_STORAGE_BACKEND=local.
UPLOADS_DIR = os.path.join(DATABASE_DIR, "uploads")
PROFILE_UPLOADS_DIR = os.path.join(DATABASE_DIR, "profile_uploads")
MAX_PROFILE_IMAGE_BYTES = 5 * 1024 * 1024

# Allowed file types for course materials (slides, PDFs, docs, etc.)
ALLOWED_EXTENSIONS = {
    "pdf", "ppt", "pptx", "doc", "docx", "xls", "xlsx",
    "txt", "md", "csv", "png", "jpg", "jpeg", "mp4", "zip",
}

app = Flask(
    __name__,
    template_folder="../Frontend/templates",
    static_folder="../Frontend/static",
)

# Trust X-Forwarded headers from Render's proxy so redirect()/url_for generate
# https URLs after the request has been passed through the edge network.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# Secret key for session cookies. In production, move this to an env variable.
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "study-planner-dev-secret")
# Bound request bodies (Drive uploads allow MAX_UPLOAD_BYTES plus multipart overhead).
app.config["MAX_CONTENT_LENGTH"] = google_drive.MAX_UPLOAD_BYTES + (1024 * 1024)


def _csrf_token():
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


app.jinja_env.globals["csrf_token"] = _csrf_token


@app.before_request
def validate_sensitive_post_csrf():
    protected_path = (
        request.path == "/settings/signin"
        or request.path.startswith("/settings/google-drive/")
        or request.path.startswith("/api/drive/")
    )
    if (
        request.method not in {"POST", "PUT", "PATCH", "DELETE"}
        or not protected_path
        or not session.get("user_id")
    ):
        return None

    expected = session.get("_csrf_token")
    supplied = request.headers.get("X-CSRF-Token") or request.form.get("_csrf_token")
    if (
        not expected
        or not supplied
        or not hmac.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8"))
    ):
        if request.path.startswith("/api/drive/"):
            return jsonify({"ok": False, "error": "Your session security token is missing or expired. Refresh this page and try again."}), 400
        abort(400, description="CSRF validation failed.")
    return None


# Every course/subject link anywhere goes through courses.course_url, exposed
# to templates as a global so call sites can't drift into inline url_for.
app.jinja_env.globals["course_url"] = courses_mod.course_url

# ExamIntel stores small JSON payloads (evidence lists, rubrics, plans) in TEXT
# columns. This filter keeps the templates declarative instead of sprinkling
# json.loads calls through the routes.
def _fromjson_filter(value):
    if value is None or value == "":
        return []
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return []

app.jinja_env.filters["fromjson"] = _fromjson_filter

# Register the AI Learning Hub API blueprint.
app.register_blueprint(ai_pkg.get_ai_blueprint())

# Register the AI Gateway's student-facing endpoints (model picker, usage
# meter, saved preference). The gateway is a library first and a web surface
# second: this is the only place a browser talks to it.
app.register_blueprint(ai_gateway_pkg.get_gateway_blueprint())

# Register the AI Gateway's admin console API (provider/model registry, quota
# rules, circuit-breaker health). Gated by the AI_GATEWAY_ADMIN_EMAILS
# allow-list, which is empty by default, so no account is an admin unless the
# deployment names one.
app.register_blueprint(ai_gateway_pkg.get_admin_blueprint())

# Register the Collaborative Workspace blueprint.
app.register_blueprint(collab_pkg.get_collaboration_blueprint())

# Register the Stash blueprints (pages + API) and start its background worker,
# unless explicitly disabled (tests, single-shot workers).
for _bp in stash_pkg.get_stash_blueprints():
    app.register_blueprint(_bp)
if os.environ.get("STASH_DISABLE_WORKER", "").lower() not in {"1", "true", "yes"}:
    stash_pkg.ensure_worker()

# Register the ExamIntel "Agents" section (pages + JSON API) and start its
# analysis worker, unless explicitly disabled (tests, single-shot workers).
for _bp in examintel_pkg.get_blueprints():
    app.register_blueprint(_bp)
if os.environ.get("EXAMINTEL_DISABLE_WORKER", "").lower() not in {"1", "true", "yes"}:
    examintel_pkg.ensure_worker()

# ---------------------------------------------------------------------------
# AI assistant quick-start affordances (shared by the floating launcher drawer
# and the full /ai-hub page — one server-rendered set, never duplicated).
# ---------------------------------------------------------------------------
AI_QUICK_ACTIONS = [
    {"label": "Explain a topic", "template": "Explain {subject} to me like I'm a beginner."},
    {"label": "Summarize notes", "template": "Summarize the key points of photosynthesis."},
    {"label": "Solve a question", "template": "Solve the following step by step: integrate x^2 from 0 to 3."},
    {"label": "Generate a quiz", "template": "Create 5 quiz questions about the periodic table."},
    {"label": "Create flashcards", "template": "Make flashcards for the key terms in genetics."},
    {"label": "Build a study plan", "template": "Make me a 1-week study plan for my statistics exam."},
]

AI_PROVIDERS = [
    {"id": "claude", "name": "Claude", "tagline": "Deep reasoning and clear explanations."},
    {"id": "gpt", "name": "GPT", "tagline": "Versatile general-purpose study assistant."},
    {"id": "gemini", "name": "Gemini", "tagline": "Great for multimodal and broad study tasks."},
]


def _is_admin():
    """True when the signed-in account is on the gateway admin allow-list."""
    uid = session.get("user_id")
    if not uid:
        return False
    user = db.get_user(uid) or {}
    return is_admin_email(user.get("email"))


@app.context_processor
def inject_ai_launcher():
    """Give every rendered page the AI assistant launcher data (quick actions
    and provider list are the single source of truth shared by drawer and page).

    The "Explain a topic" quick action's ``{subject}`` placeholder is resolved
    to the student's first course here, so a tapped card always sends a filled
    prompt instead of a literal placeholder.
    """
    subject_hint = "a topic you're studying"
    uid = session.get("user_id")
    if uid:
        user_courses = planner.list_courses(uid)
        if user_courses:
            first = user_courses[0]
            subject_hint = first.get("title") or first.get("code") or subject_hint
    quick_actions = [
        {
            "label": action["label"],
            "template": (
                action["template"].replace("{subject}", subject_hint)
                if "{subject}" in action["template"]
                else action["template"]
            ),
        }
        for action in AI_QUICK_ACTIONS
    ]
    return {
        "quick_actions": quick_actions,
        "providers": AI_PROVIDERS,
        "user_settings": db.get_settings(session["user_id"]) if session.get("user_id") else None,
        "is_admin": _is_admin(),
    }


@app.context_processor
def inject_appearance():
    """Expose the user's saved theme and text-size so base.html can render
    them onto <html> before first paint (no flash of wrong theme/size)."""
    settings = db.get_settings(session["user_id"]) if session.get("user_id") else None
    appearance = settings.get("appearance", {}) if settings else {}
    theme = appearance.get("theme", "system")
    text_size = appearance.get("text_size", "default")
    if theme not in {"system", "light", "dark"}:
        theme = "system"
    if text_size not in {"default", "large", "larger"}:
        text_size = "default"
    return {"app_theme": theme, "app_text_size": text_size}

# Sample subjects shown on the dashboard (Sakai-style course cards).
SUBJECTS = [
    {
        "slug": "animal-nutrition",
        "code": "BIO 101",
        "title": "Animal Nutrition",
        "color": "navy",
        "instructor": "Dr. K. Mensah",
        "term": "Fall 2026",
        "description": "Principles of animal nutrition, feed composition, and dietary requirements.",
    },
    {
        "slug": "genetics",
        "code": "GEN 210",
        "title": "Genetics",
        "color": "teal",
        "instructor": "Prof. A. Osei",
        "term": "Fall 2026",
        "description": "Mendelian and molecular genetics, inheritance patterns, and gene expression.",
    },
    {
        "slug": "plant-pathology",
        "code": "PLT 305",
        "title": "Plant Pathology",
        "color": "orange",
        "instructor": "Dr. E. Adjei",
        "term": "Fall 2026",
        "description": "Plant disease identification, causes, and management strategies.",
    },
    {
        "slug": "general-chemistry",
        "code": "CHE 150",
        "title": "General Chemistry",
        "color": "green",
        "instructor": "Dr. S. Boateng",
        "term": "Fall 2026",
        "description": "Atomic structure, bonding, stoichiometry, and basic chemical reactions.",
    },
    {
        "slug": "calculus-ii",
        "code": "MAT 220",
        "title": "Calculus II",
        "color": "purple",
        "instructor": "Prof. J. Amoah",
        "term": "Fall 2026",
        "description": "Integration techniques, sequences, series, and applications.",
    },
    {
        "slug": "physics-ii",
        "code": "PHY 240",
        "title": "Physics II",
        "color": "red",
        "instructor": "Dr. R. Nkrumah",
        "term": "Fall 2026",
        "description": "Electricity, magnetism, circuits, and electromagnetic waves.",
    },
]


def subject_slug(value):
    """Turn a course code or title into a stable URL slug."""
    return courses_mod.course_slug(value)


def custom_subject(row):
    """Build a Sakai-style subject dict from a row of the shared courses table.

    The row's real data only — no invented identifiers like "CRS 100".
    """
    code = row.get("course_code") or row.get("code") or ""
    return {
        "id": row.get("id"),
        "slug": subject_slug(code),
        "code": code,
        "title": row.get("title") or "To be assigned",
        "color": row.get("color") or courses_mod.auto_color(code),
        "instructor": row.get("lecturer") or "To be assigned",
        "term": row.get("term") or "Fall 2026",
        "description": row.get("description") or f"Course {code}",
    }


def user_subjects(user):
    """Return the subject cards for a user's dashboard.

    Reads the shared courses table — exactly the rows the /courses page lists —
    so dashboard cards and the /courses grid are the same data, rendered from
    the same query, and cannot drift apart again.
    """
    return [
        custom_subject(row)
        for row in courses_mod.get_user_courses((user or {}).get("id"))
    ]


def get_subject(slug):
    """Return the subject dict for a slug, or None.

    Resolves both the preloaded SUBJECTS list and any course rows from the
    shared courses table (rebuilt each call so newly-added courses become
    available immediately).
    """
    for s in SUBJECTS:
        if s["slug"] == slug:
            return s
    for row in courses_mod.all_courses():
        if subject_slug(row["course_code"]) == slug:
            return custom_subject(row)
    return None


def get_subject_files(subject):
    """Return a sorted list of uploaded material filenames for a subject.

    Read from storage rather than the directory listing, so the list is the
    same on every device and survives a redeploy.
    """
    prefix = storage.material_prefix(subject["slug"])
    names = []
    for key in storage.list_keys(prefix):
        if not key.startswith(prefix):
            continue
        name = key[len(prefix):]
        # Only direct children, matching the old per-subject folder listing.
        if name and "/" not in name:
            names.append(name)
    return sorted(names)


def user_name(user_id, users=None):
    """Resolve a user id to a display name (falls back to 'Unknown')."""
    users = users if users is not None else load_users()
    user = users.get(user_id)
    return user["name"] if user else "Unknown"


def member_names(slug):
    """Return a list of member display names for a subject's collaboration."""
    users = load_users()
    return [user_name(uid, users) for uid in collab.get_members(slug)]


def allowed_file(filename):
    """Return True if the file extension is allowed."""
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def parse_multiple_choice_text(text):
    """Extract numbered A-D question blocks from plain text or Markdown.

    Notepad/Markdown exports often bold the question heading (``**9. ...**``)
    or use lowercase option markers (``a)``). Normalize those presentation
    details before applying the shared block parser.
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for raw_line in normalized.split("\n"):
        line = re.sub(r"[*_]+", "", raw_line).strip()
        if line:
            # Accept compact authoring such as "A) one B) two" by turning
            # each option marker into its own logical line before parsing.
            lines.extend(part.strip() for part in re.split(r"\s+(?=[A-Da-d][.)]\s+)", line) if part.strip())

    questions = []
    current = None

    for line in lines:
        question_match = re.match(r"^(?:\(?\d{1,3}\)?[.)]?)(?:\s+)(.*)$", line)
        if question_match:
            if current and current["prompt"] and len(current["options"]) >= 2:
                questions.append(current)
            current = {"prompt": " ".join(question_match.group(1).split()), "options": []}
            continue

        option_match = re.match(r"^([A-Da-d])[.)]\s*(.*)$", line)
        if current and option_match:
            text = " ".join(option_match.group(2).split())
            current["options"].append({"label": option_match.group(1).upper(), "text": text})
            continue

        if current:
            if not current["options"]:
                current["prompt"] = " ".join((current["prompt"] + " " + line).split())
            else:
                last_option = current["options"][-1]
                last_option["text"] = " ".join((last_option["text"] + " " + line).split())
            continue

    if current and current["prompt"] and len(current["options"]) >= 2:
        questions.append(current)

    questions = [
        {"prompt": question["prompt"], "options": question["options"]}
        for question in questions
        if question["prompt"] and len(question["options"]) >= 2 and all(option["text"] for option in question["options"])
    ]

    if not questions:
        raise ValueError("No multiple-choice questions were found. Format questions as 1. ... followed by A. ... B. ...")
    return questions


def parse_multiple_choice_pdf(content):
    """Extract common numbered A-D question blocks from a text-based PDF."""
    try:
        import PyPDF2
    except ImportError:
        raise ValueError("PDF quiz import needs PyPDF2. Install the project requirements and try again.")

    try:
        reader = PyPDF2.PdfReader(__import__("io").BytesIO(content))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception as exc:
        raise ValueError("This PDF could not be read. Use a text-based PDF rather than a scan.") from exc

    return parse_multiple_choice_text(text)


def load_users():
    """Return {user_id: user} for every account from the SQLite database."""
    return db.load_users()


def save_users(users):
    """Legacy compatibility helper.

    User writes now go through the db module directly; this is kept so any
    remaining callers that only ever read user data still resolve.
    """
    raise NotImplementedError("User writes are handled through the db module.")


def login_required(view):
    """Route decorator that redirects unauthenticated users to the welcome page."""
    from functools import wraps

    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            return redirect(url_for("welcome"))
        return view(*args, **kwargs)

    return wrapped


@app.get("/welcome")
def welcome():
    """Render the welcome splash."""
    return render_template("welcome.html", user=current_user())


@app.get("/signup")
def signup():
    """Render the sign-up page."""
    return render_template("signup.html")


@app.post("/signup")
def signup_post():
    """Create a new user account."""
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")

    if not name or not email or not password:
        flash("Please fill in all fields.", "error")
        return redirect(url_for("signup"))

    if len(password) < 8:
        flash("Password must be at least 8 characters.", "error")
        return redirect(url_for("signup"))

    if db.get_user_by_email(email):
        flash("An account with that email already exists.", "error")
        return redirect(url_for("signup"))

    user_id = uuid.uuid4().hex
    db.create_user(user_id, name, email, generate_password_hash(password))

    session["user_id"] = user_id
    return redirect(url_for("onboarding"))


@app.get("/login")
def login():
    """Render the login page."""
    if session.get("user_id"):
        return redirect(url_for("home"))
    return render_template("login.html")


@app.post("/login")
def login_post():
    """Authenticate a user and start a session (rate-limited)."""
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    ip = request.remote_addr or "unknown"

    blocked, wait = _login_blocked(email, ip)
    if blocked:
        flash(
            f"Too many failed attempts. Your account is temporarily locked; "
            f"try again in {wait} seconds.",
            "error",
        )
        return redirect(url_for("login"))

    user = db.get_user_by_email(email)

    if user and not user.get("password"):
        flash(
            "This account signs in with Google. Use Continue with Google — or "
            "set a password once you're signed in (Settings > Sign-in methods).",
            "error",
        )
        return redirect(url_for("login"))

    # Hash comparison always runs against a real (or dummy) hash so response
    # timing does not reveal whether the email exists.
    stored = user["password"] if user else _DUMMY_PASSWORD_HASH
    if user and check_password_hash(stored, password):
        _clear_login_failures(email, ip)
        session["user_id"] = user["id"]
        flash(f"Welcome back, {user['name']}!", "success")
        return redirect(url_for("home"))

    # Count this failure before recording it so the "attempts remaining"
    # message is accurate (notably on the attempt that triggers the lockout).
    now = time.time()
    prior = _login_track.get(_login_key(email, ip), {}).get("fails", [])
    prior = [ts for ts in prior if now - ts < LOGIN_WINDOW_SECONDS]
    attempts_used = len(prior) + 1
    _record_login_failure(email, ip)
    remaining = max(0, LOGIN_MAX_ATTEMPTS - attempts_used)
    if remaining:
        flash(
            f"Invalid email or password. {remaining} "
            f"attempt{'s' if remaining != 1 else ''} remaining before a "
            "temporary lockout.",
            "error",
        )
    else:
        flash(
            f"Invalid email or password. Too many attempts — the account is "
            f"locked for {LOGIN_LOCKOUT_SECONDS} seconds.",
            "error",
        )
    return redirect(url_for("login"))


@app.get("/logout")
def logout():
    """End the user's session."""
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# Sign in with Google (OAuth 2.0, PKCE). Configured once in Settings with a
# free Google OAuth Client ID (Desktop app type); the code exchange runs with
# PKCE and needs no client secret.
# ---------------------------------------------------------------------------

def get_google_client_id():
    """Google OAuth Client ID. Deployed apps set GOOGLE_CLIENT_ID in the
    hosting environment (e.g. Render dashboard) so every user gets sign-in
    with no in-app setup; the DB value is a local-development fallback."""
    return (os.environ.get("GOOGLE_CLIENT_ID") or db.get_app_config("google_client_id") or "").strip()


def get_google_client_secret():
    """Google OAuth Client Secret, mirroring get_google_client_id()."""
    return (os.environ.get("GOOGLE_CLIENT_SECRET") or db.get_app_config("google_client_secret") or "").strip()


def google_configured_via_env():
    """True when the deployment configures Google sign-in via env vars."""
    return bool((os.environ.get("GOOGLE_CLIENT_ID") or "").strip())


@app.get("/oauth/google/start")
def oauth_google_start():
    """Begin the Google sign-in flow (no login required)."""
    client_id = get_google_client_id()
    if not client_id:
        flash(
            "Google sign-in isn't set up yet. Sign in with your password, then "
            "add your Google OAuth Client ID in Settings > Sign-in methods.",
            "error",
        )
        return redirect(url_for("login"))

    session["google_state"] = google_auth.new_state()
    session["google_verifier"] = google_auth.new_code_verifier()
    redirect_to = google_auth.redirect_uri(request.url_root)
    url = google_auth.authorize_url(
        client_id,
        redirect_to,
        session["google_state"],
        google_auth.code_challenge(session["google_verifier"]),
    )
    return redirect(url)



def _drive_courses_for_user(user_id):
    rows = courses_mod.get_user_courses(user_id)
    return rows


@app.get("/oauth/google-drive/start")
@login_required
def oauth_google_drive_start():
    """Start Google Drive OAuth (connects Drive to the signed-in user)."""
    if not google_drive.configured():
        flash(
            "Google Drive needs GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, and a "
            "strong SECRET_KEY (optionally with GOOGLE_TOKEN_ENCRYPTION_KEY) "
            "in environment settings.",
            "error",
        )
        return redirect(url_for("settings"))
    if not google_drive.client_secret():
        # drive.file + offline refresh requires confidential web client
        flash("Google Drive connection requires a Google OAuth client secret (web app client).", "error")
        return redirect(url_for("settings"))
    state = google_drive.new_state()
    verifier = google_drive.new_code_verifier()
    session["gdrive_state"] = state
    session["gdrive_verifier"] = verifier
    session["gdrive_user_id"] = current_user()["id"]
    redirect_uri_value = google_drive.redirect_uri(request.url_root)
    # Safe to log: no secret/token, just the URI that must be registered in Google Cloud.
    app.logger.info("Google Drive OAuth start: redirect_uri=%s", redirect_uri_value)
    url = google_drive.build_auth_url(
        client_id_value=google_drive.client_id(),
        redirect_uri_value=redirect_uri_value,
        state=state,
        code_verifier=verifier,
        login_hint=(current_user() or {}).get("email"),
    )
    return redirect(url)

@app.get("/oauth/google/callback")
def oauth_google_callback():
    """Handle Google's redirect; verify, link-or-create, and sign in."""
    if request.args.get("error"):
        flash("You cancelled the Google sign-in.", "error")
        return redirect(url_for("login"))

    state = session.pop("google_state", None)
    verifier = session.pop("google_verifier", None)
    if not state or not verifier or not hmac.compare_digest(state, request.args.get("state", "")):
        flash("The Google sign-in request was invalid or expired. Please try again.", "error")
        return redirect(url_for("login"))

    client_id = get_google_client_id()
    if not client_id:
        flash("Google sign-in isn't configured. Add your Client ID in Settings.", "error")
        return redirect(url_for("login"))

    code = request.args.get("code", "")
    redirect_uri_value = google_auth.redirect_uri(request.url_root)
    try:
        token = google_auth.exchange_code(
            client_id,
            redirect_uri_value,
            verifier,
            code,
            get_google_client_secret(),
        )
        claims = google_auth.verify_id_token(token["id_token"], client_id)
    except google_auth.GoogleAuthError as exc:
        flash(str(exc), "error")
        return redirect(url_for("login"))

    email = (claims.get("email") or "").strip().lower()
    sub = claims.get("sub", "")
    name = (claims.get("name") or "").strip() or email.rsplit("@", 1)[0]

    user = db.get_user_by_google_sub(sub) or db.get_user_by_email(email)
    if user:
        if not user.get("google_sub"):
            db.set_user_google_sub(user["id"], sub)
        session["user_id"] = user["id"]
        flash(f"Welcome back, {user['name']}!", "success")
        return redirect(url_for("home"))

    user_id = uuid.uuid4().hex
    db.create_user(user_id, name, email, "", google_sub=sub)
    session["user_id"] = user_id
    flash(f"Welcome! Your {name} account was created with Google.", "success")
    return redirect(url_for("onboarding"))


@app.post("/settings/password")
@login_required
def settings_password():
    """Set a password (for Google-created accounts) or change it.

    Supports both sign-in paths: an account created with Google has no
    password yet (no current-password step), and once one is set the user can
    sign in with either method. Accounts created with a password must confirm
    the current one before changing.
    """
    user = current_user()
    current = request.form.get("current_password", "")
    new_password = request.form.get("new_password", "")
    confirm = request.form.get("confirm_password", "")

    if len(new_password) < 8:
        flash("New password must be at least 8 characters.", "error")
        return redirect(url_for("settings"))

    if new_password != confirm:
        flash("New password and confirmation do not match.", "error")
        return redirect(url_for("settings"))

    if user.get("password"):
        if not check_password_hash(user["password"], current):
            flash("Current password is incorrect.", "error")
            return redirect(url_for("settings"))

    db.update_user_password(user["id"], generate_password_hash(new_password))
    flash("Password saved. You can now sign in with your password or Google.", "success")
    return redirect(url_for("settings"))


@app.post("/settings/signin")
@login_required
def settings_signin():
    """Save or remove the Google OAuth Client ID + secret (admin-only app setup).

    When Google sign-in is configured through the hosting environment
    (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET), the in-app form is locked so the
    Render dashboard stays the single source of truth for everyone.
    """
    if not _is_admin():
        abort(403)
    if google_configured_via_env():
        flash(
            "Google sign-in is managed in your hosting environment "
            "(GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET) — update those there.",
            "error",
        )
        return redirect(url_for("settings"))
    client_id = (request.form.get("google_client_id") or "").strip()
    client_secret = (request.form.get("google_client_secret") or "").strip()
    remove = request.form.get("remove") == "1"
    if remove:
        db.delete_app_config("google_client_id")
        db.delete_app_config("google_client_secret")
        flash("Google sign-in removed. Manual email/password login still works.", "success")
        return redirect(url_for("settings"))
    if not client_id:
        flash("Paste your Google OAuth Client ID to enable Google sign-in.", "error")
        return redirect(url_for("settings"))
    if len(client_id) < 10 or not re.fullmatch(r"[A-Za-z0-9\-._~]+", client_id):
        flash(
            "That doesn't look like a Google OAuth Client ID "
            "(they end in '-apps.googleusercontent.com').",
            "error",
        )
        return redirect(url_for("settings"))
    if client_secret and (len(client_secret) < 8 or not re.fullmatch(r"[A-Za-z0-9\-._~]+", client_secret)):
        flash("That doesn't look like a valid Google OAuth Client Secret.", "error")
        return redirect(url_for("settings"))
    db.set_app_config("google_client_id", client_id)
    if client_secret:
        db.set_app_config("google_client_secret", client_secret)
    flash("Google sign-in is set up. It now appears on the login page.", "success")
    return redirect(url_for("settings"))


@app.get("/settings")
@login_required
def settings():
    """Render the account settings surface and its persisted preferences."""
    user = current_user()
    ai_connections = db.get_ai_connections(user["id"])
    drive_conn = None
    try:
        drive_conn = google_drive.get_connection_masked(user["id"])
    except Exception:
        drive_conn = None
    return render_template(
        "settings.html",
        user=user,
        active_nav="settings",
        settings=db.get_settings(user["id"]),
        workspaces=db.collab_workspaces_for(user["id"]),
        ai_connections=ai_connections,
        ai_connections_by_provider={c["provider"]: c for c in ai_connections},
        google_client_id=get_google_client_id(),
        google_secret_set=bool(get_google_client_secret()),
        google_env_configured=google_configured_via_env(),
        google_redirect_uri=google_auth.redirect_uri(request.url_root),
        google_drive_configured=google_drive.configured(),
        google_drive_redirect_uri=google_drive.redirect_uri(request.url_root),
        google_drive_connection=drive_conn,
        google_drive_picker_key=google_drive.picker_api_key(),
        google_drive_scopes=" ".join(google_drive.SCOPES),
        user_has_password=bool(user.get("password")),
    )


@app.post("/settings/profile")
@login_required
def settings_profile():
    """Update the editable profile fields."""
    user = current_user()
    name = request.form.get("name", "").strip()
    display_name = request.form.get("display_name", "").strip()
    email = request.form.get("email", "").strip().lower()
    if not name or not email:
        flash("Full name and email are required.", "error")
        return redirect(url_for("settings"))
    existing = db.get_user_by_email(email)
    if existing and existing["id"] != user["id"]:
        flash("That email address is already in use.", "error")
        return redirect(url_for("settings"))
    db.update_user(user["id"], {"name": name, "display_name": display_name or None, "email": email})
    flash("Profile saved.", "success")
    return redirect(url_for("settings"))


@app.post("/settings/preferences")
@login_required
def settings_preferences():
    """Persist the settings panels as one validated patch."""
    user = current_user()
    allowed = db.get_settings(user["id"])
    notifications = {
        "deadlines": request.form.get("deadlines") == "on",
        "deadline_days": request.form.get("deadline_days", "3"),
        "weekly_digest": request.form.get("weekly_digest") == "on",
        "ai_suggestions": request.form.get("ai_suggestions") == "on",
        "workspace_activity": request.form.get("workspace_activity") == "on",
        "channel": request.form.get("channel", "in-app"),
    }
    if notifications["deadline_days"] not in {"1", "3", "7"}:
        notifications["deadline_days"] = allowed["notifications"]["deadline_days"]
    if notifications["channel"] not in {"email", "push", "in-app"}:
        notifications["channel"] = "in-app"
    updates = {}
    notification_keys = {"deadlines", "weekly_digest", "ai_suggestions", "workspace_activity", "deadline_days", "channel"}
    if notification_keys.intersection(request.form):
        updates["notifications"] = notifications
    if {"available_hours", "focus_minutes", "spaced_repetition", "planning_aggressiveness"}.intersection(request.form):
        try:
            available_hours = max(1.0, min(12.0, float(request.form.get("available_hours", 4))))
            focus_minutes = max(5, min(120, int(request.form.get("focus_minutes", 25))))
        except (TypeError, ValueError):
            available_hours, focus_minutes = 4.0, 25
        db.update_user(user["id"], {"available_hours": available_hours})
        updates["study"] = {
            "focus_minutes": focus_minutes,
            "spaced_repetition": request.form.get("spaced_repetition", "balanced"),
            "planning_aggressiveness": request.form.get("planning_aggressiveness", "balanced"),
        }
    if {"theme", "text_size", "reduce_motion"}.intersection(request.form):
        theme = request.form.get("theme", "system")
        text_size = request.form.get("text_size", "default")
        if theme not in {"system", "light", "dark"}:
            theme = allowed["appearance"].get("theme", "system")
        if text_size not in {"default", "large", "larger"}:
            text_size = allowed["appearance"].get("text_size", "default")
        if theme not in {"system", "light", "dark"}:
            theme = "system"
        if text_size not in {"default", "large", "larger"}:
            text_size = "default"
        updates["appearance"] = {
            "theme": theme,
            "text_size": text_size,
            "reduce_motion": request.form.get("reduce_motion") == "on",
        }
    if {"ai_activity", "workspace_visibility"}.intersection(request.form):
        updates["privacy"] = {
            "ai_activity": request.form.get("ai_activity") == "on",
            "workspace_visibility": request.form.get("workspace_visibility", "members"),
        }
    db.update_settings(user["id"], updates)
    flash("Settings saved.", "success")
    return redirect(url_for("settings"))


@app.post("/settings/avatar")
@login_required
def settings_avatar():
    """Store a small profile image; replace/remove is immediately visible."""
    user = current_user()
    uploaded = request.files.get("avatar")
    remove = request.form.get("remove") == "1"
    if remove:
        old = user.get("avatar_path")
        try:
            db.update_user(user["id"], {"avatar_path": None})
            if old:
                storage.delete(storage.profile_key(user["id"], _avatar_ext(old)))
        except Exception:
            app.logger.exception("Could not remove profile photo for user %s", user["id"])
            flash("We couldn't completely remove your profile photo. Please try again.", "error")
            return redirect(url_for("settings"))
        flash("Profile photo removed.", "success")
        return redirect(url_for("settings"))
    if not uploaded or not uploaded.filename:
        flash("Choose an image first.", "error")
        return redirect(url_for("settings"))
    extension_by_type = {
        "image/jpeg": "jpg",
        "image/png": "png",
        "image/gif": "gif",
        "image/webp": "webp",
    }
    if uploaded.mimetype not in extension_by_type:
        flash("Please choose a JPG, PNG, GIF, or WebP image.", "error")
        return redirect(url_for("settings"))
    uploaded.stream.seek(0, os.SEEK_END)
    size = uploaded.stream.tell()
    uploaded.stream.seek(0)
    if size == 0:
        flash("That image is empty. Please choose another photo.", "error")
        return redirect(url_for("settings"))
    if size > MAX_PROFILE_IMAGE_BYTES:
        flash("That image is larger than 5 MB. Please choose a smaller file.", "error")
        return redirect(url_for("settings"))
    extension = extension_by_type[uploaded.mimetype]
    content = uploaded.stream.read()
    signatures = {
        "image/jpeg": lambda data: data.startswith(b"\xff\xd8\xff"),
        "image/png": lambda data: data.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/gif": lambda data: data.startswith((b"GIF87a", b"GIF89a")),
        "image/webp": lambda data: (
            len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP"
        ),
    }
    if not signatures[uploaded.mimetype](content):
        flash("We couldn't read that file as an image. Please choose a valid JPG, PNG, GIF, or WebP photo.", "error")
        return redirect(url_for("settings"))
    filename = f"{user['id']}.{extension}"
    previous = user.get("avatar_path")
    try:
        storage.save(
            storage.profile_key(user["id"], extension),
            content,
            user_id=user["id"],
            filename=filename,
            content_type=uploaded.mimetype,
        )
        db.update_user(user["id"], {"avatar_path": filename})
    except Exception:
        app.logger.exception("Could not save profile photo for user %s", user["id"])
        if not previous or previous != filename:
            try:
                storage.delete(storage.profile_key(user["id"], extension))
            except Exception:
                app.logger.exception("Could not clean up failed profile photo upload for user %s", user["id"])
        flash("We couldn't save your profile photo. Please try again.", "error")
        return redirect(url_for("settings"))
    if previous and previous != filename:
        try:
            storage.delete(storage.profile_key(user["id"], _avatar_ext(previous)))
        except Exception:
            app.logger.exception("Could not clean up replaced profile photo for user %s", user["id"])
            flash("Your new photo was saved, but we couldn't clean up the previous photo.", "error")
            return redirect(url_for("settings"))
    flash("Profile photo updated.", "success")
    return redirect(url_for("settings"))


@app.errorhandler(RequestEntityTooLarge)
def handle_request_too_large(error):
    if request.path == "/settings/avatar":
        flash("That image is larger than 5 MB. Please choose a smaller file.", "error")
        return redirect(url_for("settings"))
    if request.path.startswith("/api/drive/"):
        max_mb = max(1, google_drive.MAX_UPLOAD_BYTES // (1024 * 1024))
        return jsonify({"ok": False, "error": f"File is too large. Maximum upload size is {max_mb} MB."}), 413
    return error


def _avatar_ext(filename):
    """Extension stored in users.avatar_path, e.g. "png" for "u1.png"."""
    return (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""


@app.get("/profile/avatar/<path:filename>")
@login_required
def profile_avatar(filename):
    """Serve only the current user's stored avatar."""
    user = current_user()
    if filename != user.get("avatar_path"):
        return ("", 404)
    stored = storage.load_meta(storage.profile_key(user["id"], _avatar_ext(filename)))
    if not stored:
        return ("", 404)
    return Response(
        stored["content"],
        mimetype=stored.get("content_type") or "application/octet-stream",
    )


@app.post("/settings/notifications")
@login_required
def settings_notifications():
    """Toggle the weekly digest notification preference."""
    user = current_user()
    wanted = request.form.get("notify_digest") == "on"
    db.update_settings(user["id"], {"notifications": {"weekly_digest": wanted}})
    db.log_audit(user["id"], "notification_pref", "weekly_digest=on" if wanted else "weekly_digest=off")
    flash("Notification preferences updated.", "success")
    return redirect(url_for("settings"))


def _week_context(user_id):
    """Compute the next-7-days digest summary for a user (deadlines, tasks, effort)."""
    from datetime import datetime as _dt, timedelta as _td
    today = _dt.now().date()
    week = today + _td(days=7)

    deadlines = planner.list_deadlines(user_id)
    upcoming_deadlines = [
        d for d in deadlines
        if d.get("status") != "done" and planner.parse_date(d.get("due_date"))
        and today <= planner.parse_date(d.get("due_date")) <= week
    ]
    tasks = planner.list_tasks(user_id)
    upcoming_tasks = [
        t for t in tasks
        if t.get("status") != "done" and t.get("due_date") and today <= planner.parse_date(t.get("due_date")) <= week
    ]
    courses = planner.list_courses(user_id)
    by_id = {c["id"]: c for c in courses}
    upcoming_deadlines.sort(key=lambda d: d.get("due_date", ""))
    upcoming_tasks.sort(key=lambda t: t.get("due_date", ""))
    total_minutes = sum(int(t.get("estimated_minutes") or 0) for t in upcoming_tasks)
    return {
        "week_end": week.isoformat(),
        "upcoming_deadlines": upcoming_deadlines,
        "upcoming_tasks": upcoming_tasks,
        "by_id": by_id,
        "total_minutes": total_minutes,
    }


@app.get("/export")
@login_required
def export_data():
    """Download the user's data as a JSON bundle (GDPR-style data export)."""
    from flask import Response, jsonify as _jsonify

    user = current_user()
    bundle = {
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "profile": user,
        "planner": planner.load_all().get(user["id"], {}),
        "notes": db.list_notes(user["id"]),
        "sessions": db.list_sessions(user["id"]),
        "ai_conversations": db.ai_list_conversations(user["id"]) if hasattr(db, "ai_list_conversations") else [],
        "ai_usage": db.ai_get_usage(user["id"]) if hasattr(db, "ai_get_usage") else None,
        "attempts": [
            dict(r) for r in db.connect().execute(
                "SELECT * FROM attempts WHERE user_id = ?", (user["id"],)
            ).fetchall()
        ] if _column_exists("attempts") else [],
    }
    payload = json.dumps(bundle, indent=2, default=str)
    filename = "study-planner-export.json"
    return Response(
        payload,
        mimetype="application/json",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.post("/settings/delete")
@login_required
def delete_account():
    """Permanently delete the account and all associated data."""
    user = current_user()
    confirmation = request.form.get("confirmation", "").strip()
    if confirmation not in {user["email"], "DELETE"}:
        flash("Type your account email or DELETE before removing the account.", "error")
        return redirect(url_for("settings"))
    db.log_audit(user["id"], "account_delete")
    db.delete_user(user["id"])
    session.clear()
    flash("Your account and data have been permanently deleted.", "success")
    return redirect(url_for("welcome"))


def _column_exists(table):
    """Backend-agnostic table-existence check (SQLite or Postgres)."""
    try:
        return db.table_exists(table)
    except Exception:
        return False


@app.get("/calendar/export")
@login_required
def calendar_export():
    """Download the user's deadlines and events as an .ics calendar feed."""
    from flask import Response

    user = current_user()
    from datetime import datetime as _dt

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Study Planner//Study Planner//EN",
        "CALSCALE:GREGORIAN",
    ]
    for d in planner.list_deadlines(user["id"]):
        due = planner.parse_date(d.get("due_date"))
        if not due:
            continue
        due_dt = _dt.combine(due, _dt.min.time())
        uid = f"deadline-{d['id']}@studyplanner"
        lines += [
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"DTSTAMP:{_dt.utcnow().strftime('%Y%m%dT%H%M%SZ')}",
            f"DTSTART;VALUE=DATE:{due.strftime('%Y%m%d')}",
            f"SUMMARY:{_ics_esc(d.get('title', 'Deadline'))}",
            f"DESCRIPTION:{_ics_esc(str(d.get('weight', '')))}% weight deadline",
            "END:VEVENT",
        ]
    for e in planner.list_events(user["id"]):
        start = e.get("start", "")
        if not start:
            continue
        lines.append("BEGIN:VEVENT")
        lines.append(f"UID:event-{e['id']}@studyplanner")
        lines.append(f"DTSTAMP:{_dt.utcnow().strftime('%Y%m%dT%H%M%SZ')}")
        lines.append(f"DTSTART:{_ics_dt(start)}")
        lines.append(f"SUMMARY:{_ics_esc(e.get('title', 'Event'))}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    payload = "\r\n".join(lines) + "\r\n"
    return Response(
        payload,
        mimetype="text/calendar",
        headers={"Content-Disposition": "attachment; filename=study-planner.ics"},
    )


def _ics_esc(value):
    return (value or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")


def _ics_dt(value):
    """Best-effort conversion of a 'YYYY-MM-DD HH:MM' or 'YYYY-MM-DD' to iCal."""
    from datetime import datetime as _dt
    v = (value or "").strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            d = _dt.strptime(v, fmt)
            if fmt == "%Y-%m-%d":
                return d.strftime("%Y%m%d")
            return d.strftime("%Y%m%dT%H%M%S")
        except ValueError:
            continue
    return _dt.utcnow().strftime("%Y%m%dT%H%M%SZ")


@app.get("/report")
@login_required
def report():
    """Print-friendly progress report (add ?print=1 or use browser print)."""
    user = current_user()
    overview = stats.overview(user["id"], db, planner)
    courses = planner.list_courses(user["id"])
    deadlines = planner.list_deadlines(user["id"])
    open_deadlines = [d for d in deadlines if d.get("status") != "done"]
    return render_template(
        "report.html",
        user=user,
        stats=overview,
        courses=courses,
        deadlines=open_deadlines,
        generated=time.strftime("%Y-%m-%d %H:%M"),
    )


def current_user():
    """Return the logged-in user dict, or None."""
    return db.get_user(session.get("user_id"))


@app.get("/onboarding")
@login_required
def onboarding():
    """Render the onboarding wizard; ?step= lets bookmarking/back keep position."""
    try:
        step = int(request.args.get("step", "1"))
    except ValueError:
        step = 1
    step = max(1, min(5, step))
    return render_template("onboarding.html", user=current_user(), current_step=step)


# Which step's text field gates advancing to the next step. Availability
# (step 5) is an optional number and never blocks an advance or completion.
_STEP_REQUIRED = {1: "school", 2: "program", 3: "courses", 4: "goals"}


def _prev(user, key):
    """Read a draft field from the persisted user row, as a string ("" if absent).

    A browser wizard form only submits the visible fieldset plus the hidden
    step/action inputs, so the final step and "save and finish later" would
    never see earlier answers unless we fall back to the saved draft.
    """
    if not user:
        return ""
    val = user.get(key)
    return "" if val is None else str(val)


@app.post("/onboarding")
@login_required
def onboarding_post():
    """Wizard-style POST: save a draft, advance/finish, or bail out with a draft kept."""
    user = current_user()
    user_id = user["id"]

    school = request.form.get("school", _prev(user, "school")).strip()
    program = request.form.get("program", _prev(user, "program")).strip()

    courses_raw = request.form.get("courses", "").strip()
    if courses_raw:
        courses = [c.strip() for c in courses_raw.split(",") if c.strip()]
    else:
        prior_courses = (user or {}).get("courses")
        if isinstance(prior_courses, str):
            courses = [c.strip() for c in prior_courses.split(",") if c.strip()]
        elif isinstance(prior_courses, list):
            courses = [c for c in prior_courses if c and str(c).strip()]
        else:
            courses = []

    goals = request.form.get("goals", _prev(user, "goals")).strip()

    available_hours = request.form.get("available_hours", _prev(user, "available_hours") or "4").strip()
    try:
        available_hours = float(available_hours)
    except ValueError:
        available_hours = 4
    available_hours = max(1, min(12, available_hours))

    # Always persist the draft — "save and finish later" must never lose work.
    db.save_onboarding_progress(user_id, school, program, courses, goals, available_hours)

    # Every Step 3 code becomes a real row in the shared courses table (a stub
    # with no title -> the dashboard shows "To be assigned", which the /courses
    # form completes later). Re-joining is a no-op thanks to the upsert.
    for code in courses:
        courses_mod.upsert_course(user_id, code)

    action = request.form.get("action", "continue")
    if action == "finish-later":
        flash("Progress saved — you can pick up right where you left off.", "success")
        return redirect(url_for("home"))

    try:
        step = int(request.form.get("step", "1"))
    except ValueError:
        step = 1
    step = max(1, min(5, step))

    if step >= 5:
        if not school or not program or not courses or not goals:
            flash("Let's wrap up — please finish the earlier steps first.", "error")
            return redirect(url_for("onboarding", step=5))
        db.set_user_onboarded(user_id, school, program, courses, goals, available_hours)
        flash("You're all set! Your personalized planner is ready.", "success")
        return redirect(url_for("home"))

    required = _STEP_REQUIRED[step]
    if not request.form.get(required, "").strip():
        flash("That field is required — let's fill it in before moving on.", "error")
        return redirect(url_for("onboarding", step=step))

    return redirect(url_for("onboarding", step=step + 1))


@app.get("/")
def landing():
    """Landing page: always show the welcome splash."""
    return render_template("welcome.html", user=current_user())


@app.get("/dashboard")
@login_required
def home():
    """Render the planning dashboard plus the user's subject cards.

    Each data source is pulled independently: a failure in one section fails
    that section into a visible error state (not a silent "empty"), while the
    rest of the page still renders. ``home_errors`` keys match the section ids
    the template uses, so a section can say "we couldn't load this" without
    looking like a genuine empty state.
    """
    user = current_user()
    home_errors = {}

    deadline_list = []
    task_list = []
    try:
        deadline_list = planner.list_deadlines(user["id"])
    except Exception as exc:  # noqa: BLE001 - per-section resilience
        home_errors["deadlines"] = f"Deadlines couldn't load: {exc}"

    try:
        task_list = planner.list_tasks(user["id"])
    except Exception as exc:  # noqa: BLE001
        home_errors["tasks"] = f"Tasks couldn't load: {exc}"

    checkpoint_data = None
    if "deadlines" not in home_errors and "tasks" not in home_errors:
        try:
            checkpoint_data = _home_checkpoints(user, deadline_list, task_list)
        except Exception as exc:  # noqa: BLE001
            home_errors["plan"] = f"Today's plan couldn't load: {exc}"

    subjects = []
    try:
        subjects = user_subjects(user)
    except Exception as exc:  # noqa: BLE001
        home_errors["subjects"] = f"Your subjects couldn't load: {exc}"

    courses = []
    try:
        courses = planner.list_courses(user["id"])
    except Exception as exc:  # noqa: BLE001
        home_errors["courses"] = f"Course counts couldn't load: {exc}"

    workspaces = []
    try:
        workspaces = (
            db.collab_workspaces_for(user["id"])
            if hasattr(db, "collab_workspaces_for") else []
        )
    except Exception as exc:  # noqa: BLE001
        home_errors["workspaces"] = f"Workspaces couldn't load: {exc}"

    return render_template(
        "index.html",
        user=user,
        active_nav="home",
        subjects=subjects,
        courses=courses or subjects,  # count source of truth (same table)
        deadlines=deadline_list,
        tasks=task_list,
        checkpoints=checkpoint_data,
        next_step=_build_next_step(user, checkpoint_data, deadline_list, task_list, subjects),
        availability=_home_availability(user),
        home_errors=home_errors,
        workspaces=workspaces,
    )


def _build_next_step(user, checkpoint_data, deadline_list, task_list, subjects):
    """The page's one best answer to "what should I do today?".

    Priority order: focus a task that's due now > clear overdue work > repair a
    behind-schedule deadline > explore subjects > fall back to "clear day".
    This drives the hero action card so the hero is a decision, not a poster.
    """
    if checkpoint_data and checkpoint_data.get("today_tasks"):
        t = checkpoint_data["today_tasks"][0]
        return {
            "kind": "focus",
            "title": t.get("title") or "Start your next task",
            "meta": f"Due today · {t.get('estimated_minutes') or 0} min focus",
            "href": url_for("session_page", task_id=t.get("id") or ""),
            "cta": "Start focus",
        }
    if checkpoint_data and checkpoint_data.get("overdue_tasks"):
        n = len(checkpoint_data["overdue_tasks"])
        return {
            "kind": "urgent",
            "title": f"{n} overdue {'task' if n == 1 else 'tasks'}",
            "meta": "One short win gets the day moving again.",
            "href": url_for("schedule"),
            "cta": "Review schedule",
        }
    if checkpoint_data and checkpoint_data.get("behind"):
        d = checkpoint_data["behind"][0]
        return {
            "kind": "plan",
            "title": d.get("title") or "A tight deadline",
            "meta": f"Due {d.get('due_date')} — reverse-plan the remaining steps.",
            "href": url_for("deadline_plan", deadline_id=d.get("id") or 0),
            "cta": "Rebuild plan",
        }
    if subjects:
        return {
            "kind": "subjects",
            "title": f"Browse your {len(subjects)} course{'s' if len(subjects) != 1 else ''}",
            "meta": "Open a subject to see resources, notes, and deadlines.",
            "href": url_for("courses"),
            "cta": "Open subjects",
        }
    return {
        "kind": "clear",
        "title": "All clear — the day is yours",
        "meta": "Open your schedule and block out a focused study hour.",
        "href": url_for("schedule"),
        "cta": "Open schedule",
    }


def _home_availability(user):
    """Context for the availability ring: stored hours vs the daily goal.

    ``planned`` is the sum of this calendar day's event durations (0 when the
    schedule is empty), so the tile can say "4h free" and explain what that
    means rather than showing a floating number.
    """
    available = float(user.get("available_hours") or 0) if user else 0.0
    goal = DAILY_AVAILABILITY_GOAL
    planned = 0.0
    try:
        today = planner._today().isoformat()
        planned = round(
            sum(
                int(e.get("duration_minutes") or 0)
                for e in planner.list_events(user["id"]) if (e.get("start") or "").startswith(today)
            ) / 60.0, 1,
        )
    except Exception:  # noqa: BLE001 - availability is decorative; never block the page
        planned = 0.0
    pct = round(min(available / goal, 1.0) * 100) if goal else 0
    return {
        "hours": available,
        "goal": goal,
        "planned": planned,
        "pct": pct,
    }


@app.get("/api/home/stats")
@login_required
def home_stats_api():
    """Live JSON snapshot of the Home stat tiles.

    The dashboard tiles are server-rendered (fast first paint); this endpoint
    lets the page refresh them in place so a course/deadline/task added on
    another tab shows up without a full reload, and a genuine failure reports
    an explicit error instead of silently showing "--".
    """
    user = current_user()
    try:
        deadlines = planner.list_deadlines(user["id"])
        tasks = planner.list_tasks(user["id"])
        courses = planner.list_courses(user["id"])
        return jsonify({
            "ok": True,
            "courses": len(courses),
            "deadlines": len([d for d in deadlines if d.get("status") != "done"]),
            "tasks": len([t for t in tasks if t.get("status") != "done"]),
            "available_hours": float(user.get("available_hours") or 0),
            "user_id": user.get("id"),
        })
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 500


def _home_checkpoints(user, deadline_list, task_list):
    """Build the Home 'today' checkpoints: due-now tasks, open deadlines with
    backward-plan feasibility, and 'I'm behind' recovery flags."""
    today = planner._today().isoformat()
    overdue_tasks = [t for t in task_list if t.get("status") != "done"
                     and t.get("due_date") and t.get("due_date") < today]
    today_tasks = [t for t in task_list if t.get("status") != "done"
                   and t.get("due_date") == today]

    open_deadlines = [d for d in deadline_list if d.get("status") != "done"]
    deadline_reports = {}
    behind = []
    for d in open_deadlines:
        rep = planner.deadline_feasible(user["id"], d["id"])
        deadline_reports[d["id"]] = rep
        if rep and not rep["feasible"]:
            behind.append({**d, "_report": rep})

    return {
        "today": today,
        "overdue_tasks": overdue_tasks,
        "today_tasks": today_tasks,
        "deadline_reports": deadline_reports,
        "behind": behind,
        "open_deadlines": len(open_deadlines),
    }



@app.get("/oauth/google-drive/callback")
@login_required
def oauth_google_drive_callback():
    if request.args.get("error"):
        err = (request.args.get("error") or "").strip()
        detail = (request.args.get("error_description") or "").strip()
        if err == "access_denied":
            flash("Google Drive connection was cancelled.", "error")
        elif "redirect_uri" in err or "redirect_uri" in detail:
            flash(
                "Google rejected the redirect URI. Register the exact redirect URI shown in Settings → Storage & Integrations "
                "under Authorized redirect URIs for your OAuth 2.0 Web client, then try again.",
                "error",
            )
        else:
            app.logger.warning("Google Drive OAuth error=%s detail=%s", err, detail[:200])
            flash(f"Google Drive connection failed ({err}). Please try again.", "error")
        return redirect(url_for("settings"))
    expected_state = session.pop("gdrive_state", None)
    verifier = session.pop("gdrive_verifier", None)
    expected_user = session.pop("gdrive_user_id", None)
    state = request.args.get("state", "")
    if not expected_state or not verifier or not expected_user or not hmac.compare_digest(expected_state, state):
        flash("The Google Drive connection request was invalid or expired. Please try again.", "error")
        return redirect(url_for("settings"))
    user = current_user()
    if not user or user["id"] != expected_user:
        flash("For your security, please sign in and try connecting Google Drive again.", "error")
        return redirect(url_for("login"))
    if not google_drive.configured():
        flash("Google Drive isn't configured on this server.", "error")
        return redirect(url_for("settings"))
    code = request.args.get("code", "")
    redirect_uri_value = google_drive.redirect_uri(request.url_root)
    try:
        token = google_drive.exchange_code(code=code, redirect_uri_value=redirect_uri_value, code_verifier=verifier)
        access_token = token.get("access_token")
        if not access_token:
            raise google_drive.DriveError("Google did not return an access token.")
        userinfo = google_drive.fetch_userinfo(access_token)
        email = (userinfo.get("email") or "").strip().lower()
        sub = (userinfo.get("sub") or "").strip()
        if not sub:
            raise google_drive.DriveError("Google account identity could not be verified.")
        refresh_token = token.get("refresh_token")
        existing = google_drive.get_connection(user["id"])
        if not refresh_token and not (existing and existing.get("encrypted_refresh_token")):
            flash("Google did not provide a reusable Drive authorization. Please remove app access in your Google Account and connect again.", "error")
            return redirect(url_for("settings"))
        expires_in = int(token.get("expires_in") or 3600)
        saved = google_drive.upsert_connection(
            user["id"],
            google_account_id=sub,
            google_email=email,
            refresh_token=refresh_token,
            access_token_expiry=int(time.time()) + max(60, expires_in - 60),
            scopes=token.get("scope") or " ".join(google_drive.SCOPES),
            status="connected",
        )
        try:
            # Ensure root folder and sync bookkeeping exist (idempotent).
            access = google_drive.get_access_token(user["id"])
            google_drive.ensure_root_folder(user["id"], access)
            google_drive.ensure_sync_state(user["id"], saved["id"])
        except Exception as setup_exc:
            # Do not leave a half-initialised connection looking healthy.
            detail = str(setup_exc) if isinstance(setup_exc, google_drive.DriveError) else "Google Drive setup did not finish."
            google_drive.mark_connection_status(user["id"], "error", detail)
            raise
        db.log_audit(user["id"], "google_drive_connected", email)
        flash("Google Drive connected. Your Study Planner folder is ready.", "success")
    except google_drive.DriveError as exc:
        db.log_audit(user["id"], "google_drive_connect_failed", str(exc)[:200])
        msg = str(exc)
        if "redirect_uri" in (getattr(exc, "code", "") or "") or "redirect_uri" in msg:
            msg = (
                "Google rejected the redirect URI. Register the exact redirect URI shown in Settings → Storage & Integrations "
                "under Authorized redirect URIs for your OAuth 2.0 Web client, then try again."
            )
        flash(msg, "error")
    except Exception:
        db.log_audit(user["id"], "google_drive_connect_failed", "unexpected")
        app.logger.exception("Google Drive OAuth callback setup failed")
        flash("Google Drive setup did not finish. Please reconnect Google Drive and try again.", "error")
    return redirect(url_for("settings"))


@app.post("/settings/google-drive/disconnect")
@login_required
def google_drive_disconnect():
    user = current_user()
    try:
        google_drive.disconnect_connection(user["id"], revoke=True)
        db.log_audit(user["id"], "google_drive_disconnected")
        flash("Google Drive disconnected. Files already in your Google Drive were not deleted.", "success")
    except Exception:
        flash("Could not disconnect Google Drive cleanly. Please try again.", "error")
    return redirect(url_for("settings"))


@app.post("/settings/google-drive/sync")
@login_required
def google_drive_sync_now():
    user = current_user()
    try:
        result = google_drive.sync_resources(user["id"])
        db.log_audit(user["id"], "google_drive_sync", json.dumps({"changes": result.get("changes_seen", 0), "tracked": result.get("tracked", 0)}))
        flash(f"Google Drive synced. {result.get('tracked', 0)} tracked resources checked.", "success")
    except google_drive.DriveError as exc:
        flash(str(exc), "error")
    except Exception:
        flash("Could not sync Google Drive right now.", "error")
    return redirect(url_for("settings"))


@app.post("/settings/google-drive/ensure-folders")
@login_required
def google_drive_ensure_folders():
    user = current_user()
    try:
        access = google_drive.get_access_token(user["id"])
        google_drive.ensure_root_folder(user["id"], access)
        ensured = google_drive.ensure_course_structure_for_user(user["id"], access, _drive_courses_for_user(user["id"]))
        db.log_audit(user["id"], "google_drive_folders_ensured", str(len(ensured)))
        flash("Course folders are ready in Google Drive.", "success")
    except google_drive.DriveError as exc:
        flash(str(exc), "error")
    except Exception:
        flash("Could not create Drive folders right now.", "error")
    return redirect(url_for("settings"))


def _drive_course_or_404(user_id, course_code):
    for c in courses_mod.get_user_courses(user_id):
        if (c.get("code") or "").strip().lower() == (course_code or "").strip().lower() or str(c.get("id")) == str(course_code):
            return c
    return None


def _drive_auth_guard(user_id):
    conn = google_drive.get_connection(user_id)
    if not conn or conn.get("status") == "disconnected":
        return None, ("Google Drive is not connected.", 400)
    return conn, None


@app.get("/api/drive/status")
@login_required
def api_drive_status():
    user = current_user()
    return jsonify({"ok": True, "configured": google_drive.configured(), "connection": google_drive.get_connection_masked(user["id"])})


@app.get("/api/drive/picker-token")
@login_required
def api_drive_picker_token():
    user = current_user()
    conn, err = _drive_auth_guard(user["id"])
    if err:
        return jsonify({"ok": False, "error": err[0]}), err[1]
    try:
        token = google_drive.get_access_token(user["id"])
        # return short-lived access token for Picker only; never refresh token
        return jsonify({"ok": True, "access_token": token, "expires_in": 300})
    except google_drive.DriveError as exc:
        code = 401 if exc.reauth else 400
        return jsonify({"ok": False, "error": str(exc), "reauth": exc.reauth}), code


@app.get("/api/drive/resources")
@login_required
def api_drive_resources():
    user = current_user()
    conn, err = _drive_auth_guard(user["id"])
    if err:
        return jsonify({"ok": False, "error": err[0], "resources": []}), err[1]
    try:
        items = google_drive.list_resources(
            user["id"],
            course_code=(request.args.get("course_code") or "").strip() or None,
            semester=(request.args.get("semester") or "").strip() or None,
            category=(request.args.get("category") or "").strip() or None,
            q=(request.args.get("q") or "").strip() or None,
            limit=request.args.get("limit", 200),
            offset=request.args.get("offset", 0),
        )
        return jsonify({"ok": True, "resources": items})
    except google_drive.DriveError as exc:
        code = 401 if exc.reauth else 400
        return jsonify({"ok": False, "error": str(exc), "reauth": exc.reauth}), code


@app.post("/api/drive/upload")
@login_required
def api_drive_upload():
    user = current_user()
    if not user:
        return jsonify({"ok": False, "error": "Your session is no longer valid. Please sign in again."}), 401
    conn, err = _drive_auth_guard(user["id"])
    if err:
        return jsonify({"ok": False, "error": err[0]}), err[1]
    file = request.files.get("file")
    if not file or not file.filename:
        return jsonify({"ok": False, "error": "Choose a file to upload."}), 400
    course_code = (request.form.get("course_code") or "").strip()
    course = _drive_course_or_404(user["id"], course_code)
    if not course:
        return jsonify({"ok": False, "error": "Select a valid course."}), 400
    category = (request.form.get("category") or "Other Resources").strip()
    if category not in google_drive.RESOURCE_CATEGORIES:
        return jsonify({"ok": False, "error": "Select a valid category."}), 400
    try:
        res = google_drive.upload_resource(
            user["id"], course=course, file_storage=file,
            category=category,
            description=(request.form.get("description") or "").strip(),
            academic_year=(request.form.get("academic_year") or course.get("term") or "General").strip(),
            semester=(request.form.get("semester") or "General").strip(),
        )
        db.log_audit(user["id"], "drive_upload", json.dumps({"resource_id": res["id"], "course": course.get("code"), "name": res.get("title")})[:500])
        return jsonify({"ok": True, "resource": google_drive._resource_row_to_dict(res)})
    except google_drive.DriveError as exc:
        if exc.reauth:
            code = 401
        elif exc.status and 400 <= exc.status < 500 and exc.status != 401:
            code = exc.status
        else:
            code = 400
        app.logger.warning(
            "Drive upload rejected for user %s (file=%r, body_bytes=%s): %s",
            user["id"], (file.filename or "")[:120], request.content_length, exc,
        )
        return jsonify({"ok": False, "error": str(exc), "reauth": exc.reauth}), code
    except Exception:
        app.logger.exception("Google Drive upload failed")
        return jsonify({"ok": False, "error": "Upload failed. Please try again."}), 500


@app.post("/api/drive/import")
@login_required
def api_drive_import():
    user = current_user()
    conn, err = _drive_auth_guard(user["id"])
    if err:
        return jsonify({"ok": False, "error": err[0]}), err[1]
    payload = request.get_json(silent=True) or {}
    course = _drive_course_or_404(user["id"], (payload.get("course_code") or "").strip())
    if not course:
        return jsonify({"ok": False, "error": "Select a valid course."}), 400
    google_file_id = (payload.get("google_file_id") or "").strip()
    if not google_file_id:
        return jsonify({"ok": False, "error": "Missing Google Drive file."}), 400
    category = (payload.get("category") or "Other Resources").strip()
    if category not in google_drive.RESOURCE_CATEGORIES:
        return jsonify({"ok": False, "error": "Select a valid category."}), 400
    try:
        res = google_drive.import_resource(
            user["id"], course=course, google_file_id=google_file_id, category=category,
            description=(payload.get("description") or "").strip(),
            academic_year=(payload.get("academic_year") or course.get("term") or "General").strip(),
            semester=(payload.get("semester") or "General").strip(),
        )
        db.log_audit(user["id"], "drive_import", json.dumps({"resource_id": res["id"], "file_id": google_file_id})[:500])
        return jsonify({"ok": True, "resource": google_drive._resource_row_to_dict(res)})
    except google_drive.DriveError as exc:
        code = 401 if exc.reauth else 400
        return jsonify({"ok": False, "error": str(exc), "reauth": exc.reauth}), code
    except Exception:
        app.logger.exception("Google Drive import failed")
        return jsonify({"ok": False, "error": "Import failed. Please try again."}), 500


@app.post("/api/drive/resources/<resource_id>/rename")
@login_required
def api_drive_rename(resource_id):
    user = current_user()
    payload = request.get_json(silent=True) or {}
    title = (payload.get("title") or "").strip()
    if not title:
        return jsonify({"ok": False, "error": "Title is required."}), 400
    try:
        res = google_drive.rename_resource(user["id"], resource_id, title=title)
        db.log_audit(user["id"], "drive_rename", resource_id)
        return jsonify({"ok": True, "resource": google_drive._resource_row_to_dict(res)})
    except google_drive.DriveError as exc:
        code = 401 if exc.reauth else 400
        return jsonify({"ok": False, "error": str(exc)}), code
    except Exception:
        app.logger.exception("Google Drive rename failed")
        return jsonify({"ok": False, "error": "Rename failed. Please try again."}), 500


@app.post("/api/drive/resources/<resource_id>/move")
@login_required
def api_drive_move(resource_id):
    user = current_user()
    payload = request.get_json(silent=True) or {}
    course = _drive_course_or_404(user["id"], (payload.get("course_code") or "").strip())
    if not course:
        return jsonify({"ok": False, "error": "Select a valid course."}), 400
    category = (payload.get("category") or "Other Resources").strip()
    if category not in google_drive.RESOURCE_CATEGORIES:
        return jsonify({"ok": False, "error": "Select a valid category."}), 400
    try:
        res = google_drive.move_resource(user["id"], resource_id, course=course, category=category, academic_year=(payload.get("academic_year") or course.get("term") or "General").strip(), semester=(payload.get("semester") or "General").strip())
        db.log_audit(user["id"], "drive_move", resource_id)
        return jsonify({"ok": True, "resource": google_drive._resource_row_to_dict(res)})
    except google_drive.DriveError as exc:
        code = 401 if exc.reauth else 400
        return jsonify({"ok": False, "error": str(exc)}), code
    except Exception:
        app.logger.exception("Google Drive move failed")
        return jsonify({"ok": False, "error": "Move failed. Please try again."}), 500


@app.post("/api/drive/resources/<resource_id>/remove")
@login_required
def api_drive_remove_reference(resource_id):
    user = current_user()
    try:
        google_drive.remove_resource_reference(user["id"], resource_id)
        db.log_audit(user["id"], "drive_remove_reference", resource_id)
        return jsonify({"ok": True})
    except google_drive.DriveError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception:
        app.logger.exception("Google Drive remove reference failed")
        return jsonify({"ok": False, "error": "Remove failed. Please try again."}), 500


@app.post("/api/drive/resources/<resource_id>/delete")
@login_required
def api_drive_delete_resource(resource_id):
    user = current_user()
    # explicit confirmation must be provided
    payload = request.get_json(silent=True) or {}
    if (payload.get("confirm") or "").strip().upper() != "DELETE":
        return jsonify({"ok": False, "error": "Type DELETE to confirm permanent Google Drive deletion."}), 400
    try:
        google_drive.delete_resource_from_drive(user["id"], resource_id)
        db.log_audit(user["id"], "drive_delete_file", resource_id)
        return jsonify({"ok": True})
    except google_drive.DriveError as exc:
        code = 401 if exc.reauth else 400
        return jsonify({"ok": False, "error": str(exc)}), code
    except Exception:
        app.logger.exception("Google Drive delete failed")
        return jsonify({"ok": False, "error": "Delete failed. Please try again."}), 500


@app.get("/api/drive/resources/<resource_id>/preview")
@login_required
def api_drive_preview(resource_id):
    user = current_user()
    try:
        result = google_drive.preview_resource(user["id"], resource_id)
        if result.get("kind") == "link":
            return jsonify({"ok": True, "kind": "link", "url": result.get("url")})
        # proxy bytes
        access = google_drive.get_access_token(user["id"])
        row = google_drive.get_resource(user["id"], resource_id)
        meta = result.get("meta") or {}
        mime = result.get("mime_type") or meta.get("mimeType") or "application/octet-stream"
        # stream proxied content (authorized)
        resp = google_drive.drive_download(row["google_file_id"], access)
        def generate():
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk
        safe_name = secure_filename(result.get("name") or "preview") or "preview"
        return Response(
            stream_with_context(generate()),
            mimetype=mime,
            headers={
                "Content-Disposition": f'inline; filename="{safe_name}"',
                "Content-Security-Policy": "sandbox; default-src 'none'; object-src 'none'; base-uri 'none'",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )
    except google_drive.DriveError as exc:
        code = 401 if exc.reauth else (exc.status or 400)
        return jsonify({"ok": False, "error": str(exc)}), code
    except Exception:
        app.logger.exception("Google Drive preview failed")
        return jsonify({"ok": False, "error": "Preview failed. Please try again."}), 500


@app.get("/api/drive/resources/<resource_id>/download")
@login_required
def api_drive_download(resource_id):
    user = current_user()
    try:
        result = google_drive.download_resource(user["id"], resource_id)
        if result.get("kind") == "bytes":
            return Response(result["content"], mimetype=result.get("mime_type") or "application/octet-stream", headers={"Content-Disposition": f"attachment; filename=\"{result.get('filename','download').replace('\"','')}\""})
        resp = result["response"]
        def generate():
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk
        return Response(stream_with_context(generate()), mimetype=result.get("mime_type") or "application/octet-stream", headers={"Content-Disposition": f"attachment; filename=\"{(result.get('filename') or 'download').replace('\"','')}\""})
    except google_drive.DriveError as exc:
        code = 401 if exc.reauth else 400
        return jsonify({"ok": False, "error": str(exc)}), code
    except Exception:
        app.logger.exception("Google Drive download failed")
        return jsonify({"ok": False, "error": "Download failed. Please try again."}), 500


@app.post("/api/drive/sync")
@login_required
def api_drive_sync():
    user = current_user()
    try:
        result = google_drive.sync_resources(user["id"])
        return jsonify(result)
    except google_drive.DriveError as exc:
        code = 401 if exc.reauth else 400
        return jsonify({"ok": False, "error": str(exc), "reauth": exc.reauth}), code
    except Exception:
        app.logger.exception("Google Drive sync failed")
        return jsonify({"ok": False, "error": "Sync failed. Please try again."}), 500

@app.get("/subject/<slug>")
@login_required
def subject(slug):
    """Render a Sakai-style page for a single subject."""
    user = current_user()
    subject_info = get_subject(slug)
    # Prefer the current user's own course row for this slug over any other
    # user's row (or the preloaded samples) — the sidebar lists user_subjects,
    # so the banner, deadlines, tasks and notes must all point at the SAME
    # row the student actually owns. Shared workspaces (collab) still resolve
    # by slug when the visitor owns no matching course.
    if user:
        for row in courses_mod.get_user_courses(user["id"]):
            if courses_mod.course_slug(row["code"]) == slug:
                subject_info = custom_subject(row)
                break
    if not subject_info:
        flash("Subject not found.", "error")
        return redirect(url_for("home"))

    tool = request.args.get("tool", "home")
    if tool not in ("home", "resources", "assignments", "notes", "focus",
                    "calendar", "grades", "collab", "quizzes"):
        tool = "home"

    users = load_users()
    is_member = collab.is_member(slug, user["id"]) if user else False
    shared_files = collab.get_materials(slug)
    previewable_extensions = {
        "pdf", "txt", "md", "markdown", "csv", "png", "jpg", "jpeg", "gif", "webp", "mp4", "webm"
    }
    requested_view = request.args.get("view", "")
    preview_file = next((item for item in shared_files if item["filename"] == requested_view), None)
    preview_extension = (
        preview_file["filename"].rsplit(".", 1)[-1].lower()
        if preview_file and "." in preview_file["filename"] else ""
    )
    if preview_extension not in previewable_extensions:
        preview_file = None

    # Course-scoped planner/db data (only meaningful for rows backed by the
    # courses table, which carry a uuid id; the preloaded sample subjects have
    # none, so their workspace shows empty lists rather than all the user's).
    course_id = subject_info.get("id")
    course_deadlines = (
        [d for d in planner.list_deadlines(user["id"]) if d.get("course_id") == course_id]
        if course_id else []
    )
    course_tasks = (
        [t for t in planner.list_tasks(user["id"]) if t.get("course_id") == course_id]
        if course_id else []
    )
    course_notes = db.list_notes(user["id"], course_id=course_id) if course_id else []
    course_events = (
        [e for e in planner.list_events(user["id"]) if e.get("course_id") == course_id]
        if course_id else []
    )

    drive_conn = None
    try:
        drive_conn = google_drive.get_connection_masked(user["id"]) if user else None
    except Exception:
        drive_conn = None
    return render_template(
        "subject.html",
        active_tool=tool,
        user=user,
        active_nav="courses",
        subject=subject_info,
        subjects=user_subjects(user),
        files=get_subject_files(subject_info),
        is_member=is_member,
        invite_code=collab.get_subject_code(slug),
        member_names=member_names(slug),
        shared_files=shared_files,
        user_name=user_name,
        quizzes=collab.list_quizzes(slug),
        personal_quizzes=db.list_personal_quizzes(user["id"], slug),
        deadlines=course_deadlines,
        tasks=course_tasks,
        notes=course_notes,
        calendar_events=course_events,
        preview_file=preview_file,
        preview_extension=preview_extension,
        google_drive_connected=bool(drive_conn and drive_conn.get("connected")),
        google_drive_configured=google_drive.configured(),
        drive_categories=google_drive.RESOURCE_CATEGORIES,
        google_drive_max_upload_bytes=google_drive.MAX_UPLOAD_BYTES,
        google_drive_max_upload_mb=max(1, google_drive.MAX_UPLOAD_BYTES // (1024 * 1024)),
        google_drive_accept=google_drive.ALLOWED_UPLOAD_ACCEPT,
        google_drive_picker_key=google_drive.picker_api_key(),
        google_client_id=get_google_client_id(),
        google_drive_app_id=(os.environ.get("GOOGLE_APP_ID") or google_drive.client_id().split("-")[0] if google_drive.client_id() else ""),
        google_drive_scope="https://www.googleapis.com/auth/drive.file",
    )


@app.post("/subject/<slug>/upload")
@login_required
def subject_upload(slug):
    """Upload a course material file for a subject."""
    subject_info = get_subject(slug)
    if not subject_info:
        flash("Subject not found.", "error")
        return redirect(url_for("home"))

    file = request.files.get("material")
    if not file or file.filename == "":
        flash("Please choose a file to upload.", "error")
        return redirect(url_for("subject", slug=slug, tool="resources"))

    if not allowed_file(file.filename):
        flash("That file type is not allowed.", "error")
        return redirect(url_for("subject", slug=slug, tool="resources"))

    filename = secure_filename(file.filename)
    if not filename:
        flash("That file name is not usable.", "error")
        return redirect(url_for("subject", slug=slug, tool="resources"))

    # Avoid clobbering an existing material.
    uniqued = filename
    count = 1
    while storage.exists(storage.material_key(slug, uniqued)):
        stem, ext = os.path.splitext(filename)
        uniqued = f"{stem}_{count}{ext}"
        count += 1

    storage.save(
        storage.material_key(slug, uniqued),
        file.read(),
        user_id=current_user()["id"],
        filename=uniqued,
        content_type=file.mimetype,
    )
    collab.add_material(slug, uniqued, current_user()["id"])
    flash(f"Uploaded '{uniqued}' successfully.", "success")
    return redirect(url_for("subject", slug=slug, tool="resources"))


def _material_response(slug, filepath, as_attachment):
    """Shared body for the download and inline-preview routes."""
    subject_info = get_subject(slug)
    if not subject_info:
        flash("Subject not found.", "error")
        return redirect(url_for("home"))

    stored = storage.load_meta(storage.material_key(slug, filepath))
    if not stored:
        flash("That file is no longer available.", "error")
        return redirect(url_for("subject", slug=slug, tool="resources"))

    response = Response(
        stored["content"],
        mimetype=stored.get("content_type") or "application/octet-stream",
    )
    name = stored.get("filename") or filepath
    disposition = "attachment" if as_attachment else "inline"
    response.headers["Content-Disposition"] = (
        f'{disposition}; filename="{name}"'
    )
    return response


@app.get("/subject/<slug>/download/<path:filepath>")
@login_required
def subject_download(slug, filepath):
    """Serve an uploaded course material file for download."""
    return _material_response(slug, filepath, as_attachment=True)


@app.get("/subject/<slug>/open/<path:filepath>")
@login_required
def subject_open(slug, filepath):
    """Open an uploaded course material inline when the browser supports previewing it."""
    return _material_response(slug, filepath, as_attachment=False)


@app.post("/subject/<slug>/personal-quiz/import")
@login_required
def personal_quiz_import(slug):
    if not get_subject(slug):
        flash("Course not found.", "error")
        return redirect(url_for("home"))
    uploaded = request.files.get("question_pdf")
    if not uploaded or not uploaded.filename:
        flash("Choose a PDF, Markdown, or text file containing numbered multiple-choice questions.", "error")
        return redirect(url_for("subject", slug=slug, tool="quizzes"))
    extension = uploaded.filename.rsplit(".", 1)[-1].lower() if "." in uploaded.filename else ""
    if extension not in {"pdf", "md", "txt", "markdown"}:
        flash("Use a PDF, Markdown, or text file.", "error")
        return redirect(url_for("subject", slug=slug, tool="quizzes"))
    content = uploaded.read()
    if len(content) > 12 * 1024 * 1024:
        flash("Keep the PDF below 12 MB.", "error")
        return redirect(url_for("subject", slug=slug, tool="quizzes"))
    try:
        questions = parse_multiple_choice_pdf(content) if extension == "pdf" else parse_multiple_choice_text(content.decode("utf-8-sig"))
        duration = max(1, min(int(request.form.get("duration_minutes") or 30), 180))
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("subject", slug=slug, tool="quizzes"))
    title = request.form.get("title", "").strip() or uploaded.filename.rsplit(".", 1)[0]
    quiz = db.create_personal_quiz(current_user()["id"], slug, title, duration, questions)
    flash(f"Imported {len(questions)} questions. Your answer key will be requested after the attempt.", "success")
    return redirect(url_for("personal_quiz_take", quiz_id=quiz["id"]))


@app.get("/personal-quiz/<quiz_id>")
@login_required
def personal_quiz_take(quiz_id):
    quiz = db.get_personal_quiz(quiz_id, current_user()["id"])
    if not quiz:
        flash("Practice quiz not found.", "error")
        return redirect(url_for("home"))
    if quiz["answer_key"]:
        return redirect(url_for("personal_quiz_result", quiz_id=quiz_id))
    return render_template("personal_quiz_take.html", user=current_user(), active_nav="practice", quiz=quiz)


@app.post("/personal-quiz/<quiz_id>/submit")
@login_required
def personal_quiz_submit(quiz_id):
    quiz = db.get_personal_quiz(quiz_id, current_user()["id"])
    if not quiz:
        flash("Practice quiz not found.", "error")
        return redirect(url_for("home"))
    responses = {str(index): request.form.get(f"q{index}", "").upper() for index in range(len(quiz["questions"]))}
    db.save_personal_responses(quiz_id, current_user()["id"], responses)
    return redirect(url_for("personal_quiz_key", quiz_id=quiz_id))


@app.get("/personal-quiz/<quiz_id>/answer-key")
@login_required
def personal_quiz_key(quiz_id):
    quiz = db.get_personal_quiz(quiz_id, current_user()["id"])
    if not quiz:
        flash("Practice quiz not found.", "error")
        return redirect(url_for("home"))
    return render_template("personal_quiz_key.html", user=current_user(), active_nav="practice", quiz=quiz)


@app.post("/personal-quiz/<quiz_id>/answer-key")
@login_required
def personal_quiz_mark(quiz_id):
    quiz = db.get_personal_quiz(quiz_id, current_user()["id"])
    if not quiz:
        flash("Practice quiz not found.", "error")
        return redirect(url_for("home"))
    key = {str(index): request.form.get(f"a{index}", "").upper() for index in range(len(quiz["questions"]))}
    if any(not answer for answer in key.values()):
        flash("Enter an answer for every question before marking.", "error")
        return redirect(url_for("personal_quiz_key", quiz_id=quiz_id))
    db.mark_personal_quiz(quiz_id, current_user()["id"], key)
    return redirect(url_for("personal_quiz_result", quiz_id=quiz_id))


@app.get("/personal-quiz/<quiz_id>/result")
@login_required
def personal_quiz_result(quiz_id):
    quiz = db.get_personal_quiz(quiz_id, current_user()["id"])
    if not quiz or not quiz["answer_key"]:
        return redirect(url_for("personal_quiz_take", quiz_id=quiz_id))
    return render_template("personal_quiz_result.html", user=current_user(), active_nav="practice", quiz=quiz)


@app.post("/subject/<slug>/collab/join")
@login_required
def collab_join(slug):
    """Join a subject's collaboration using its invite code."""
    subject_info = get_subject(slug)
    if not subject_info:
        flash("Subject not found.", "error")
        return redirect(url_for("home"))

    code = request.form.get("code", "").strip()
    user = current_user()

    if not code:
        flash("Please enter the collaboration code.", "error")
        return redirect(url_for("subject", slug=slug, tool="collab"))

    if not collab.subject_code_match(slug, code):
        flash("That code is not valid for this collaboration.", "error")
        return redirect(url_for("subject", slug=slug, tool="collab"))

    if collab.is_member(slug, user["id"]):
        flash("You are already part of this collaboration.", "success")
        return redirect(url_for("subject", slug=slug, tool="collab"))

    collab.add_member(slug, user["id"])
    flash(f"Joined the {subject_info['title']} collaboration!", "success")
    return redirect(url_for("subject", slug=slug, tool="collab"))


@app.post("/subject/<slug>/collab/leave")
@login_required
def collab_leave(slug):
    """Leave a subject's collaboration."""
    if not get_subject(slug):
        flash("Subject not found.", "error")
        return redirect(url_for("home"))

    collab.remove_member(slug, current_user()["id"])
    flash("You left the collaboration.", "success")
    return redirect(url_for("subject", slug=slug, tool="collab"))


@app.get("/quiz/take")
@login_required
def quiz_take_page():
    """A page to enter a quiz invite code and try it."""
    quizzes = None
    error = None
    if request.args.get("code"):
        quiz = collab.find_quiz_by_code(request.args.get("code"))
        if quiz:
            return redirect(url_for("quiz_take", quiz_id=quiz["id"]))
        error = "No quiz found for that code."
    return render_template("quiz_take.html", user=current_user(), active_nav="practice", subjects=user_subjects(current_user()), error=error)


@app.get("/quiz/<quiz_id>")
@login_required
def quiz_take(quiz_id):
    """Render a quiz for a user to attempt."""
    quiz = collab.get_quiz(quiz_id)
    if not quiz:
        flash("Quiz not found.", "error")
        return redirect(url_for("home"))

    subject_info = get_subject(quiz["subject"])
    return render_template(
        "quiz.html",
        user=current_user(),
        active_nav="practice",
        subjects=user_subjects(current_user()),
        quiz=quiz,
        subject=subject_info,
        active_tool="quizzes",
        user_name=user_name,
    )


@app.post("/quiz/<quiz_id>/attempt")
@login_required
def quiz_attempt(quiz_id):
    """Grade a submitted quiz attempt."""
    quiz = collab.get_quiz(quiz_id)
    if not quiz:
        flash("Quiz not found.", "error")
        return redirect(url_for("home"))

    if not collab.is_member(quiz["subject"], current_user()["id"]):
        flash("You must join the course collaboration to take this quiz.", "error")
        return redirect(url_for("quiz_take", quiz_id=quiz_id))

    score = 0
    total = len(quiz["questions"])
    for i, question in enumerate(quiz["questions"]):
        chosen = request.form.get(f"q{i}", "")
        if chosen.isdigit() and int(chosen) == question["correct"]:
            score += 1

    collab.add_attempt(quiz_id, current_user()["id"], score, total)
    flash(f"You scored {score} out of {total}.", "success")
    return redirect(url_for("quiz_take", quiz_id=quiz_id))


@app.post("/subject/<slug>/quiz")
@login_required
def quiz_create(slug):
    """Create a new quiz for a subject's collaboration."""
    subject_info = get_subject(slug)
    if not subject_info:
        flash("Subject not found.", "error")
        return redirect(url_for("home"))

    title = request.form.get("title", "").strip()
    description = request.form.get("description", "").strip()

    questions = []
    idx = 0
    while request.form.get(f"q{idx}_prompt"):
        prompt = request.form.get(f"q{idx}_prompt", "").strip()
        options = [request.form.get(f"q{idx}_opt{o}", "").strip() for o in range(4)]
        correct_raw = request.form.get(f"q{idx}_correct", "0")
        correct = int(correct_raw) if correct_raw.isdigit() and 0 <= int(correct_raw) < 4 else 0

        if prompt and any(options):
            questions.append(
                {
                    "prompt": prompt,
                    "options": options,
                    "correct": correct,
                }
            )
        idx += 1

    if not title or not questions:
        flash("Please provide a title and at least one complete question.", "error")
        return redirect(url_for("subject", slug=slug, tool="quizzes"))

    quiz = collab.create_quiz(slug, title, description, questions, current_user()["id"])
    flash(f"Quiz '{quiz['title']}' created. Share the invite code: {quiz['invite_code']}", "success")
    return redirect(url_for("subject", slug=slug, tool="quizzes"))


@app.get("/quiz/<quiz_id>/results")
@login_required
def quiz_results(quiz_id):
    """Show results/leaderboard for a quiz."""
    quiz = collab.get_quiz(quiz_id)
    if not quiz:
        flash("Quiz not found.", "error")
        return redirect(url_for("home"))

    subject_info = get_subject(quiz["subject"])
    users = load_users()
    attempts = collab.get_attempts(quiz_id)

    # Aggregate best score per user for the leaderboard.
    best = {}
    for a in attempts:
        uid = a["user_id"]
        if uid not in best or a["score"] > best[uid]["score"]:
            best[uid] = {"score": a["score"], "total": a["total"]}

    rows = [
        {
            "name": user_name(uid, users),
            "score": v["score"],
            "total": v["total"],
            "is_you": uid == current_user()["id"],
        }
        for uid, v in sorted(best.items(), key=lambda kv: (-kv[1]["score"], kv[0]))
    ]

    return render_template(
        "quiz_results.html",
        user=current_user(),
        active_nav="practice",
        subjects=user_subjects(current_user()),
        quiz=quiz,
        subject=subject_info,
        active_tool="quizzes",
        rows=rows,
    )


@app.get("/about")
@login_required
def about():
    """Render the About page."""
    return render_template("about.html", user=current_user())


@app.get("/task")
@login_required
def task():
    """Practice (tasks + focus) now lives on the merged Schedule page."""
    return redirect(url_for("schedule"))


@app.post("/task")
@login_required
def task_add():
    """Create a new task."""
    user = current_user()
    course_id = request.form.get("course_id")
    deadline_id = request.form.get("deadline_id")
    if deadline_id == "":
        deadline_id = None
    if course_id == "":
        course_id = None
    planner.add_task(
        user["id"],
        course_id=course_id,
        deadline_id=deadline_id,
        title=request.form.get("title", ""),
        due_date=request.form.get("due_date", ""),
        estimated_minutes=int(request.form.get("estimated_minutes") or 60),
        priority=request.form.get("priority", "medium"),
    )
    flash("Task added.", "success")
    return redirect(url_for("schedule"))


@app.post("/task/<task_id>/toggle")
@login_required
def task_toggle(task_id):
    """Flip a task between todo and done."""
    user = current_user()
    planner.toggle_task(user["id"], task_id)
    back = request.form.get("next") or url_for("schedule")
    return redirect(back)


# ---------------------------------------------------------------------------
# Courses
# ---------------------------------------------------------------------------

@app.get("/courses")
@login_required
def courses():
    """Render the course & semester management page."""
    user = current_user()
    return render_template(
        "courses.html",
        user=user,
        active_nav="courses",
        courses=planner.list_courses(user["id"]),
        colors=courses_mod.COURSE_COLORS,
        default_term=courses_mod.DEFAULT_TERM,
    )


@app.post("/courses")
@login_required
def courses_add():
    """Create a new course."""
    user = current_user()
    planner.create_course(
        user["id"],
        code=request.form.get("course_code", request.form.get("code", "")),
        title=request.form.get("title", ""),
        lecturer=request.form.get("lecturer", ""),
        term=request.form.get("term", ""),
        credits=request.form.get("credits", 0),
        description=request.form.get("description", ""),
        schedule=request.form.get("schedule", ""),
        color=request.form.get("color", ""),
    )
    flash("Course added.", "success")
    return redirect(url_for("courses"))


@app.post("/courses/<course_id>/update")
@login_required
def courses_update(course_id):
    """Edit a course's mutable details in place (code is immutable)."""
    user = current_user()
    course = courses_mod.update_course(
        user["id"],
        course_id,
        title=request.form.get("title", ""),
        lecturer=request.form.get("lecturer", ""),
        term=request.form.get("term", ""),
        credits=request.form.get("credits", 0),
        description=request.form.get("description", ""),
        schedule=request.form.get("schedule", ""),
        color=request.form.get("color", ""),
    )
    if course:
        flash("Course updated.", "success")
    else:
        flash("Course not found.", "error")
    return redirect(url_for("courses"))


@app.post("/courses/<course_id>/delete")
@login_required
def courses_delete(course_id):
    """Permanently delete a course and all of its course-scoped data."""
    user = current_user()
    if courses_mod.delete_course(user["id"], course_id):
        flash(
            "Course and all of its course data were permanently deleted.",
            "success",
        )
    else:
        flash("Course not found.", "error")
    return redirect(url_for("courses"))


@app.get("/courses/<course_id>")
@login_required
def course_detail(course_id):
    """Legacy tabbed course page — retired.

    Permanent redirect to the canonical /subject/<slug> workspace so old links
    and bookmarks keep resolving. All new UI links through courses.course_url.
    """
    user = current_user()
    course = planner.get_course(user["id"], course_id)
    if not course:
        flash("Course not found.", "error")
        return redirect(url_for("courses"))
    return redirect(courses_mod.course_url(course), code=301)


# ---------------------------------------------------------------------------
# Calendar
# ---------------------------------------------------------------------------

@app.get("/calendar")
@login_required
def calendar():
    """Calendar now lives on the merged Schedule page."""
    return redirect(url_for("schedule"))


@app.post("/calendar")
@login_required
def calendar_add():
    """Create a new calendar event."""
    user = current_user()
    course_id = request.form.get("course_id")
    if course_id == "":
        course_id = None
    planner.create_event(
        user["id"],
        type=request.form.get("type", "other"),
        title=request.form.get("title", ""),
        course_id=course_id,
        start=request.form.get("start", ""),
        duration_minutes=request.form.get("duration_minutes", 60),
        recurrence=request.form.get("recurrence", "none"),
        weekday=request.form.get("weekday", ""),
    )
    flash("Event added.", "success")
    return redirect(url_for("schedule"))


@app.post("/calendar/<event_id>/delete")
@login_required
def calendar_delete(event_id):
    """Delete a calendar event."""
    user = current_user()
    planner.delete_event(user["id"], event_id)
    flash("Event removed.", "success")
    return redirect(url_for("schedule"))


# ---------------------------------------------------------------------------
# Schedule (merged Calendar + Practice)
# ---------------------------------------------------------------------------

@app.get("/schedule")
@login_required
def schedule():
    """Render the Schedule page: calendar events, deadlines, tasks, and a focus CTA on one page."""
    user = current_user()
    return render_template(
        "schedule.html",
        user=user,
        active_nav="schedule",
        events=planner.list_events(user["id"]),
        deadlines=planner.list_deadlines(user["id"]),
        tasks=planner.list_tasks(user["id"]),
        courses=planner.list_courses(user["id"]),
        courses_by_id={c["id"]: c for c in planner.list_courses(user["id"])},
        open_tasks=sum(1 for t in planner.list_tasks(user["id"]) if t["status"] != "done"),
    )


# ---------------------------------------------------------------------------
# Deadlines
# ---------------------------------------------------------------------------

@app.get("/deadlines")
@login_required
def deadlines():
    """Render the deadline & assessment manager."""
    user = current_user()
    return render_template("deadlines.html", user=user, active_nav="schedule", deadlines=planner.list_deadlines(user["id"]), courses=planner.list_courses(user["id"]), courses_by_id={c["id"]: c for c in planner.list_courses(user["id"])})


@app.post("/deadlines")
@login_required
def deadlines_add():
    """Create a new deadline."""
    user = current_user()
    planner.create_deadline(
        user["id"],
        course_id=request.form.get("course_id"),
        title=request.form.get("title", ""),
        type=request.form.get("type", "assignment"),
        due_date=request.form.get("due_date", ""),
        weight=request.form.get("weight", 0),
        estimated_hours=request.form.get("estimated_hours", 0),
    )
    flash("Deadline added.", "success")
    return redirect(url_for("deadlines"))


@app.get("/deadlines/<deadline_id>")
@login_required
def deadline_detail(deadline_id):
    """Render a single deadline with its lead-up steps."""
    user = current_user()
    deadline = planner.get_deadline(user["id"], deadline_id)
    if not deadline:
        flash("Deadline not found.", "error")
        return redirect(url_for("deadlines"))
    course = planner.get_course(user["id"], deadline.get("course_id")) if deadline.get("course_id") else None
    all_tasks = {t["id"]: t for t in planner.list_tasks(user["id"])}
    steps = [all_tasks[tid] for tid in deadline.get("steps", []) if tid in all_tasks]
    report = planner.deadline_feasible(user["id"], deadline_id)
    return render_template(
        "deadline_detail.html",
        user=user,
        active_nav="schedule",
        deadline=deadline,
        course=course,
        steps=steps,
        report=report,
        remaining_days=planner.remaining_hours,
    )


@app.post("/deadlines/<deadline_id>/step")
@login_required
def deadline_step_add(deadline_id):
    """Add a manual lead-up step to a deadline."""
    user = current_user()
    deadline = planner.get_deadline(user["id"], deadline_id)
    if not deadline:
        flash("Deadline not found.", "error")
        return redirect(url_for("deadlines"))
    planner.add_task(
        user["id"],
        deadline_id=deadline_id,
        course_id=deadline.get("course_id"),
        title=request.form.get("title", ""),
        due_date=request.form.get("due_date", deadline.get("due_date")),
        estimated_minutes=int(request.form.get("estimated_minutes") or 60),
        priority=request.form.get("priority", "medium"),
    )
    flash("Step added.", "success")
    return redirect(url_for("deadline_detail", deadline_id=deadline_id))


@app.post("/deadlines/<deadline_id>/complete")
@login_required
def deadline_complete(deadline_id):
    """Mark a deadline as completed."""
    user = current_user()
    planner.complete_deadline(user["id"], deadline_id)
    flash("Deadline marked complete.", "success")
    return redirect(request.form.get("back") or url_for("deadlines"))


@app.post("/deadlines/<deadline_id>/delete")
@login_required
def deadline_delete(deadline_id):
    """Delete a deadline and its auto/manual lead-up steps."""
    user = current_user()
    if planner.delete_deadline(user["id"], deadline_id):
        flash("Deadline and its lead-up steps deleted.", "success")
    else:
        flash("Deadline not found.", "error")
    back = request.form.get("back") or url_for("deadlines")
    return redirect(back)


@app.post("/deadlines/<deadline_id>/plan")
@login_required
def deadline_plan(deadline_id):
    """Backward auto-plan a deadline into daily lead-up steps (Home checkpoint)."""
    user = current_user()
    if not planner.get_deadline(user["id"], deadline_id):
        flash("Deadline not found.", "error")
        return redirect(url_for("deadlines"))
    created = planner.auto_plan_deadline(user["id"], deadline_id)
    flash(f"Backward plan created: {len(created)} step(s) before the due date.", "success")
    return redirect(url_for("deadline_detail", deadline_id=deadline_id))


@app.post("/deadlines/<deadline_id>/recover")
@login_required
def deadline_recover(deadline_id):
    """'I'm behind' recovery: rebuild the lead-up plan into the time remaining."""
    user = current_user()
    if not planner.get_deadline(user["id"], deadline_id):
        flash("Deadline not found.", "error")
        return redirect(url_for("deadlines"))
    report = planner.recovery_plan(user["id"], deadline_id)
    if report and report.get("recovery"):
        flash("Recovery plan rebuilt to fit your remaining time.", "success")
    elif report:
        flash("This deadline is still on track — no recovery needed.", "info")
    else:
        flash("Recovery plan built.", "success")
    return redirect(url_for("deadline_detail", deadline_id=deadline_id))


@app.get("/progress")
@login_required
def progress():
    """Render the Progress overview with real computed statistics."""
    user = current_user()
    overview = stats.overview(user["id"], db, planner)
    course_map = {c["id"]: c for c in planner.list_courses(user["id"])}
    for s in overview["low_confidence_sessions"]:
        s["_when"] = time.strftime("%b %d", time.localtime(s.get("started_at") or 0))
        s["_course"] = course_map.get(s.get("course_id"))
    return render_template(
        "progress.html",
        user=user,
        active_nav="progress",
        stats=overview,
        course_map=course_map,
        week=stats.weekly_minutes(user["id"], db),
    )


@app.get("/ai")
@login_required
def ai_hub():
    """Render the AI Learning Hub full-page view.

    Shares the exact same ai/_panel.html partial the floating drawer uses, so
    the two layouts can never drift apart. The drawer is the primary entry
    point; this route just lets someone pin the AI to a full browser tab.
    """
    return render_template("ai_hub.html", user=current_user())


@app.get("/admin/ai-gateway")
@login_required
def ai_gateway_admin_page():
    """Admin console for the AI Gateway (providers, models, quotas, health).

    A non-admin is redirected Home rather than shown a forbidden page: the link
    is never offered to them, and confirming the route exists tells a student
    nothing useful. The API endpoints still answer 403 on their own, so this is
    ergonomics, not the security boundary.
    """
    if not _is_admin():
        return redirect(url_for("home"))
    return render_template(
        "admin/ai_gateway.html", user=current_user(), active_nav="admin"
    )


# ---------------------------------------------------------------------------
# Focus Timer + Study Sessions (Flow A: Home -> Task -> Timer -> Reflection)
# ---------------------------------------------------------------------------

@app.get("/session")
@login_required
def session_page():
    """Render the Focus Timer. Accepts ?task_id= or ?course_id= as context."""
    user = current_user()
    task_id = request.args.get("task_id")
    course_id = request.args.get("course_id")
    task = planner.get_task(user["id"], task_id) if task_id else None
    course = planner.get_course(user["id"], course_id) if course_id else None
    courses = planner.list_courses(user["id"])
    return render_template(
        "session.html",
        user=user,
        active_nav="schedule",
        task=task,
        course=course,
        courses=courses,
        courses_by_id={c["id"]: c for c in courses},
        tasks=planner.list_tasks(user["id"]),
        sessions=db.list_sessions(user["id"], limit=10),
    )


@app.post("/session/complete")
@login_required
def session_complete():
    """Record a completed study session and its reflection.

    If confidence is low (<= 2) the user is routed into Practice (quiz) so the
    core loop keeps momentum; otherwise they return where they started.
    """
    user = current_user()
    duration_minutes = request.form.get("duration_minutes", "0")
    try:
        duration_minutes = int(float(duration_minutes))
    except (TypeError, ValueError):
        duration_minutes = 0

    course_id = request.form.get("course_id") or None
    task_id = request.form.get("task_id") or None
    slug = request.form.get("slug") or None
    confidence = request.form.get("confidence")
    notes = request.form.get("notes") or None

    sess = db.create_session(
        user["id"],
        duration_minutes=duration_minutes,
        course_id=course_id,
        task_id=task_id,
        slug=slug,
    )
    try:
        conf = int(confidence)
    except (TypeError, ValueError):
        conf = None
    if conf is not None:
        db.set_session_reflection(sess["id"], user["id"], confidence=conf, notes=notes)

    flash("Session recorded. Nice work!", "success")

    # Route low-confidence, testable sessions into a course's practice tab —
    # never into the invite-code entry page, which is a dead end for someone
    # who just said "I'm lost".
    if conf is not None and conf <= 2:
        course = planner.get_course(user["id"], course_id) if course_id else None
        if not course and slug:
            course = get_subject(slug)
        if course:
            return redirect(courses_mod.course_url(course, "quizzes"))
        return redirect(url_for("session_page"))

    back = request.form.get("back") or request.referrer or url_for("dashboard")
    return redirect(back)


@app.post("/session/<session_id>/delete")
@login_required
def session_delete(session_id):
    user = current_user()
    db.delete_session(session_id, user["id"])
    flash("Session removed.", "success")
    back = request.form.get("back") or request.referrer or url_for("progress")
    return redirect(back)


# ---------------------------------------------------------------------------
# Notes
# ---------------------------------------------------------------------------

@app.get("/notes")
@login_required
def notes():
    """Render the Notes page (all of the user's study notes)."""
    user = current_user()
    courses = planner.list_courses(user["id"])
    by_id = {c["id"]: c for c in courses}
    note_list = db.list_notes(user["id"])
    for n in note_list:
        n["course_label"] = by_id.get(n.get("course_id"), {}).get("title", "")
    return render_template("notes.html", user=user, active_nav="practice", notes=note_list, courses=courses)


@app.post("/notes")
@login_required
def notes_create():
    """Create a new note."""
    user = current_user()
    title = request.form.get("title", "").strip()
    body = request.form.get("body", "").strip()
    course_id = request.form.get("course_id") or None
    topic = request.form.get("topic", "").strip()
    if not title:
        flash("Please give the note a title.", "error")
    else:
        db.create_note(user["id"], title=title, body=body, course_id=course_id, topic=topic)
        flash("Note saved.", "success")
    back = request.form.get("back") or url_for("notes")
    return redirect(back)


@app.post("/notes/<note_id>/update")
@login_required
def notes_update(note_id):
    """Update a note's title/body/topic."""
    user = current_user()
    db.update_note(
        note_id,
        user["id"],
        title=request.form.get("title"),
        body=request.form.get("body"),
        topic=request.form.get("topic") or "",
    )
    flash("Note updated.", "success")
    back = request.form.get("back") or url_for("notes")
    return redirect(back)


@app.post("/notes/<note_id>/delete")
@login_required
def notes_delete(note_id):
    """Delete a note."""
    user = current_user()
    db.delete_note(note_id, user["id"])
    flash("Note deleted.", "success")
    back = request.form.get("back") or url_for("notes")
    return redirect(back)


if __name__ == "__main__":
    # Bind to the PORT provided by the host (Render sets PORT; default 5000 for
    # local runs). Debug is off by default so production workers are safe.
    port = int(os.environ.get("PORT", "5000"))
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(host="0.0.0.0", port=port, debug=debug)
