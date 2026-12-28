"""Tests for the single-source-of-truth courses layer (Backend/courses.py).

The two screenshots this fix targets — dashboard "My Subjects" vs. the
/courses page disagreeing — are impossible once both read get_user_courses,
and the onboarding-stub vs. Add-Course duplicate is impossible once both write
through upsert_course (UNIQUE(user_id, course_code)).
"""

import json
import os
import sys
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import db
import courses
import planner
import storage
from stash import repository as stash_repository

db.init_db()


class CoursesTest(unittest.TestCase):
    def setUp(self):
        self.uid = "courses-test-user"
        self.other = "courses-test-other"
        for uid in (self.uid, self.other):
            db._execute("DELETE FROM courses WHERE user_id = ?", (uid,))
            db._execute("DELETE FROM users WHERE id = ?", (uid,))
        db.create_user(self.uid, "Courses Test", "courses@example.com", "hash")
        db.create_user(self.other, "Other User", "other@example.com", "hash")

    def tearDown(self):
        for uid in (self.uid, self.other):
            db._execute("DELETE FROM courses WHERE user_id = ?", (uid,))
            db._execute("DELETE FROM users WHERE id = ?", (uid,))

    def test_normalize_course_code(self):
        self.assertEqual(db.normalize_course_code("dcit  204"), "DCIT 204")
        self.assertEqual(db.normalize_course_code("DCIT 204"), "DCIT 204")
        self.assertEqual(db.normalize_course_code("  stat   222\n"), "STAT 222")
        self.assertEqual(db.normalize_course_code(None), "")
        self.assertEqual(db.normalize_course_code("  "), "")

    def test_onboarding_stub_then_manual_add_same_course_dont_duplicate(self):
        # Onboarding-style: a code-only stub.
        courses.upsert_course(self.uid, "dcit 204")
        # The /courses form later completes the details.
        full = courses.upsert_course(
            self.uid,
            "DCIT 204",
            title="Data Structures & Algorithms",
            lecturer="Dr. Mensah",
            credits="3",
            schedule="Mon & Wed 10:00",
        )
        rows = courses.get_user_courses(self.uid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], full["id"])
        self.assertEqual(rows[0]["title"], "Data Structures & Algorithms")
        self.assertEqual(rows[0]["lecturer"], "Dr. Mensah")
        self.assertEqual(rows[0]["credits"], 3)

    def test_manual_add_then_stub_rerun_does_not_clobber(self):
        first = courses.upsert_course(
            self.uid, "DCIT 204", title="Real Title", credits="4"
        )
        # A later onboarding/rerun upsert with no details must not wipe them.
        courses.upsert_course(self.uid, "Dcit  204")
        rows = courses.get_user_courses(self.uid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], first["id"])
        self.assertEqual(rows[0]["title"], "Real Title")
        self.assertEqual(rows[0]["credits"], 4)

    def test_stub_renders_to_be_assigned_without_fake_id(self):
        courses.upsert_course(self.uid, "DCIT 204")
        row = courses.get_user_courses(self.uid)[0]
        self.assertEqual(row["code"], "DCIT 204")
        self.assertEqual(row["title"], "To be assigned")
        self.assertEqual(row["instructor"], "To be assigned")
        self.assertFalse(row["id"].startswith("CRS"))
        self.assertNotIn("CRS", row["code"] + row["title"])

    def test_uppercase_enforced_at_write_time(self):
        courses.upsert_course(self.uid, "uGRC 227")
        self.assertEqual(courses.get_user_courses(self.uid)[0]["code"], "UGRC 227")

    def test_auto_color_resolved_and_stable(self):
        a = courses.upsert_course(self.uid, "DCIT 204")
        b = courses.upsert_course(self.uid, "STAT 222")
        for c in (a, b):
            self.assertIn(c["color"], courses.COURSE_COLORS)
        # Same code -> same stored hue on every read (no per-render flutter).
        self.assertEqual(
            a["color"],
            courses.get_user_courses(self.uid)[0]["color"],
        )

    def test_courses_are_scoped_per_user(self):
        courses.upsert_course(self.uid, "DCIT 204")
        courses.upsert_course(self.other, "BIO 101")
        self.assertEqual(len(courses.get_user_courses(self.uid)), 1)
        self.assertEqual(courses.get_user_courses(self.uid)[0]["code"], "DCIT 204")
        self.assertEqual(len(courses.get_user_courses(self.other)), 1)
        self.assertIsNone(courses.get_course(self.uid, "nope"))

    def test_legacy_json_codes_become_stub_rows_once(self):
        def run_migration():
            conn = db._conn_context()
            try:
                db._migrate_legacy_courses(conn)
                conn.commit()
            finally:
                conn.close()

        db.update_user(self.uid, {"courses_json": json.dumps(["dcit 204", "Stat 222"])})
        run_migration()
        rows = courses.get_user_courses(self.uid)
        self.assertEqual([r["code"] for r in rows], ["DCIT 204", "STAT 222"])
        self.assertEqual(rows[0]["title"], "To be assigned")
        # Re-running the migration (every boot) must not duplicate anything.
        run_migration()
        self.assertEqual(len(courses.get_user_courses(self.uid)), 2)

    def test_update_course_edits_fields_but_never_the_code(self):
        c = courses.upsert_course(
            self.uid, "DCIT 204",
            title="Old Title", lecturer="Dr. A", credits="3", schedule="Mon", color="navy",
        )
        updated = courses.update_course(
            self.uid, c["id"],
            title="New Title",
            lecturer="Dr. B",
            credits="4",
            schedule="Tue",
            description="Now with details",
            color="teal",
        )
        self.assertEqual(updated["code"], "DCIT 204")
        self.assertEqual(updated["title"], "New Title")
        self.assertEqual(updated["lecturer"], "Dr. B")
        self.assertEqual(updated["credits"], 4)
        self.assertEqual(updated["schedule"], "Tue")
        self.assertEqual(updated["description"], "Now with details")
        self.assertEqual(updated["color"], "teal")
        # Still exactly one row — the edit never spawns a sibling via upsert.
        self.assertEqual(len(courses.get_user_courses(self.uid)), 1)

    def test_update_course_is_scoped_to_owner(self):
        c = courses.upsert_course(self.uid, "DCIT 204", title="Mine")
        # Trying to edit someone else's row via the foreign id returns None.
        self.assertIsNone(courses.update_course(self.other, c["id"], title="Hijacked"))
        self.assertEqual(courses.get_course(self.uid, c["id"])["title"], "Mine")

    def test_update_course_clears_blank_fields_back_to_assigned(self):
        c = courses.upsert_course(self.uid, "DCIT 204", title="Titled", lecturer="Lecturer")
        courses.update_course(self.uid, c["id"], lecturer="")
        rows = courses.get_user_courses(self.uid)
        self.assertEqual(rows[0]["title"], "Titled")
        self.assertEqual(rows[0]["lecturer"], "To be assigned")

    def test_delete_course_removes_only_the_owned_row(self):
        a = courses.upsert_course(self.uid, "DCIT 204")
        courses.upsert_course(self.uid, "STAT 222")
        courses.upsert_course(self.other, "BIO 101")
        self.assertTrue(courses.delete_course(self.uid, a["id"]))
        rows = courses.get_user_courses(self.uid)
        self.assertEqual([r["code"] for r in rows], ["STAT 222"])
        # The other user's course is untouched.
        self.assertEqual(courses.get_user_courses(self.other)[0]["code"], "BIO 101")
        # Deleting again (or someone else's id) is a no-op.
        self.assertFalse(courses.delete_course(self.uid, a["id"]))


class CoursesRoutesTest(unittest.TestCase):
    def setUp(self):
        self.uid = "courses-route-user"
        db._execute("DELETE FROM courses WHERE user_id = ?", (self.uid,))
        db._execute("DELETE FROM users WHERE id = ?", (self.uid,))
        db.create_user(self.uid, "Route Test", "route@example.com", "hash")

        from app import app
        app.config["TESTING"] = True
        self.client = app.test_client()
        with self.client.session_transaction() as s:
            s["user_id"] = self.uid
            s["user_name"] = "Route Test"

    def tearDown(self):
        db._execute("DELETE FROM courses WHERE user_id = ?", (self.uid,))
        db._execute("DELETE FROM users WHERE id = ?", (self.uid,))

    def test_dashboard_and_courses_page_agree(self):
        # Onboarding-style stubs, then a full Add-Course entry.
        courses.upsert_course(self.uid, "dcit 204")
        courses.upsert_course(self.uid, "STAT 222")
        self.client.post(
            "/courses",
            data={
                "code": "Dcit  208",
                "title": "Systems Programming",
                "lecturer": "Dr. Osei", "credits": "3",
                "description": "", "schedule": "", "color": "",
            },
        )

        dash = self.client.get("/dashboard").data.decode()
        page = self.client.get("/courses").data.decode()

        # Same canonical codes on both pages, uppercase, no fabricated "CRS".
        for code in ("DCIT 204", "STAT 222", "DCIT 208"):
            self.assertIn(code, dash)
            self.assertIn(code, page)
        self.assertNotIn("CRS ", dash)

        # Dashboard cards point at the real course detail rows.
        self.assertIn("<span class=\"course-card__title\">To be assigned</span>", dash)
        self.assertIn("Systems Programming", dash)

        rows = courses.get_user_courses(self.uid)
        self.assertEqual([r["code"] for r in rows], ["DCIT 204", "DCIT 208", "STAT 222"])

    def test_courses_post_creates_normalized_upserted_row(self):
        r = self.client.post(
            "/courses",
            data={
                "code": "dcit  204",
                "title": "Data Structures", "lecturer": "", "credits": "3",
                "description": "", "schedule": "", "color": "",
            },
        )
        self.assertEqual(r.status_code, 302)
        rows = courses.get_user_courses(self.uid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["code"], "DCIT 204")

    def test_courses_post_accepts_template_course_code_field(self):
        r = self.client.post(
            "/courses",
            data={
                "course_code": "math 101",
                "title": "Calculus", "lecturer": "", "credits": "3",
                "description": "", "schedule": "", "color": "",
            },
        )
        self.assertEqual(r.status_code, 302)
        rows = courses.get_user_courses(self.uid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["code"], "MATH 101")

    def test_courses_update_route_edits_row_and_redirects(self):
        c = courses.upsert_course(self.uid, "DCIT 204", title="Old", color="navy")
        r = self.client.post(
            "/courses/" + c["id"] + "/update",
            data={"title": "Renamed", "lecturer": "Dr. X", "credits": "2",
                  "schedule": "", "description": "", "color": "teal"},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 302)
        row = courses.get_course(self.uid, c["id"])
        self.assertEqual(row["title"], "Renamed")
        self.assertEqual(row["color"], "teal")

    def test_courses_delete_route_removes_row_and_redirects(self):
        c = courses.upsert_course(self.uid, "DCIT 204")
        r = self.client.post(
            "/courses/" + c["id"] + "/delete",
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 302)
        self.assertIsNone(courses.get_course(self.uid, c["id"]))


class CoursesPageModernizationTest(unittest.TestCase):
    """Invariants for the modernized courses page.

    The grid renders first (courses are the content); Add-a-course lives behind
    a triggered modal, the colour picker is see-and-pick swatches rather than
    a native name dropdown, and the live preview reflects the typed values.
    """

    def setUp(self):
        self.uid = "courses-page-user"
        db._execute("DELETE FROM courses WHERE user_id = ?", (self.uid,))
        db._execute("DELETE FROM users WHERE id = ?", (self.uid,))
        db.create_user(self.uid, "Page Test", "page@example.com", "hash")

        from app import app
        app.config["TESTING"] = True
        self.client = app.test_client()
        with self.client.session_transaction() as s:
            s["user_id"] = self.uid
            s["user_name"] = "Page Test"

    def tearDown(self):
        db._execute("DELETE FROM courses WHERE user_id = ?", (self.uid,))
        db._execute("DELETE FROM users WHERE id = ?", (self.uid,))

    def _page(self):
        r = self.client.get("/courses")
        self.assertEqual(r.status_code, 200)
        return r.data.decode()

    def test_courses_render_first_add_form_is_triggered_not_permanent(self):
        courses.upsert_course(self.uid, "DCIT 204")
        html = self._page()
        # The grid of existing courses comes first; the add form is inside a
        # hidden modal after it — not permanent page real estate above the fold.
        self.assertLess(html.index('class="courses-grid"'), html.index('id="add-course-modal"'))
        self.assertIn("course-card course-card--", html)
        self.assertIn('id="add-course-trigger"', html)
        # The old inline "Add a Course" card is gone.
        self.assertNotIn(">Add a Course<", html)

    def test_modal_is_a_hidden_dialog(self):
        html = self._page()
        self.assertIn('id="add-course-modal"', html)
        self.assertIn('class="modal"', html)
        self.assertIn('aria-hidden="true"', html)
        self.assertIn('role="dialog"', html)
        self.assertIn('aria-modal="true"', html)
        self.assertIn('aria-labelledby="add-course-title"', html)
        self.assertIn('class="modal__backdrop"', html)
        self.assertIn('id="cancel-add-course"', html)
        self.assertNotIn('class="dashboard-heading"', html)

    def test_color_is_swatch_picker_not_native_select(self):
        html = self._page()
        self.assertIn('role="radiogroup"', html)
        # Auto pill + six palette swatches, each aligning to the stored hues.
        self.assertEqual(html.count('class="color-swatch"'), 6)
        self.assertIn('class="color-swatch color-swatch--auto"', html)
        for hue in ("navy", "teal", "orange", "green", "purple", "red"):
            self.assertIn('data-color="%s"' % hue, html, hue)
        # No native <select> inside the course form. Scope this to the modal:
        # the page also renders the shared AI drawer, whose gateway-backed model
        # picker is a legitimate <select> and is covered by test_ai_launcher.
        form = html[html.index('id="add-course-modal"'):html.index("</main>")]
        self.assertNotIn("<select", form)

    def test_live_preview_updates_with_typed_values(self):
        html = self._page()
        self.assertIn('id="course-preview-card"', html)
        self.assertIn('id="preview-code"', html)
        self.assertIn('id="preview-title"', html)
        # Placeholder text matches what a stub row card renders.
        self.assertIn(">DCIT 204<", html)
        self.assertIn(">To be assigned<", html)
        # The hidden colour input keeps the no-JS fallback working.
        self.assertIn('name="color"', html)
        self.assertIn('type="hidden"', html)

    def test_field_grid_uses_consistent_responsive_layout(self):
        html = self._page()
        self.assertIn('class="course-form__grid"', html)
        self.assertIn('name="course_code"', html)
        self.assertIn('class="field"', html)
        self.assertIn("field--narrow", html)
        self.assertIn('name="credits"', html)
        self.assertIn('type="number"', html)
        self.assertIn('min="0"', html)
        self.assertIn('max="12"', html)
        self.assertIn('name="description"', html)
        self.assertIn('class="course-form__footer"', html)

    def test_post_accepts_new_course_code_field(self):
        r = self.client.post(
            "/courses",
            data={
                "course_code": "dcit  204",
                "title": "Picked from the new form", "credits": "3",
                "color": "purple",
            },
        )
        self.assertEqual(r.status_code, 302)
        row = courses.get_user_courses(self.uid)[0]
        self.assertEqual(row["code"], "DCIT 204")
        self.assertEqual(row["title"], "Picked from the new form")
        self.assertEqual(row["color"], "purple")


class CourseCascadeDeleteTest(unittest.TestCase):
    """Deleting a course must purge its rows/blobs, not merely unlink them."""

    UID = "courses-cascade-user"
    OTHER = "courses-cascade-other"
    SLUGS = ("zzt-901", "zzt-902", "zzt-903", "zzb-111")

    def setUp(self):
        self._cleanup()
        db.create_user(self.UID, "Cascade User", "cascade@example.com", "hash")
        db.create_user(self.OTHER, "Cascade Other", "cascade-other@example.com", "hash")

    def tearDown(self):
        self._cleanup()

    def _cleanup(self):
        for uid in (self.UID, self.OTHER):
            doc_sub = "SELECT id FROM stash_documents WHERE user_id = ?"
            card_sub = "SELECT id FROM stash_cards WHERE document_id IN (" + doc_sub + ")"
            for sql in (
                "DELETE FROM stash_card_states WHERE user_id = ?",
                "DELETE FROM stash_highlights WHERE user_id = ?",
                "DELETE FROM stash_notes WHERE user_id = ?",
                "DELETE FROM stash_card_states WHERE card_id IN (" + card_sub + ")",
                "DELETE FROM stash_highlights WHERE card_id IN (" + card_sub + ")",
                "DELETE FROM stash_notes WHERE card_id IN (" + card_sub + ")",
            ):
                db._execute(sql, (uid,))
            for sql in (
                "DELETE FROM stash_progress WHERE user_id = ?",
                "DELETE FROM stash_jobs WHERE document_id IN (" + doc_sub + ")",
                "DELETE FROM stash_cards WHERE document_id IN (" + doc_sub + ")",
                "DELETE FROM stash_chunks WHERE document_id IN (" + doc_sub + ")",
                "DELETE FROM stash_sections WHERE document_id IN (" + doc_sub + ")",
                "DELETE FROM stash_documents WHERE user_id = ?",
                "DELETE FROM notes WHERE user_id = ?",
                "DELETE FROM sessions WHERE user_id = ?",
                "DELETE FROM personal_quizzes WHERE user_id = ?",
                "DELETE FROM planner_events WHERE user_id = ?",
                "DELETE FROM planner_deadlines WHERE user_id = ?",
                "DELETE FROM planner_tasks WHERE user_id = ?",
                "DELETE FROM academic_resources WHERE user_id = ?",
                "DELETE FROM drive_folders WHERE user_id = ?",
                "DELETE FROM memberships WHERE user_id = ?",
                "DELETE FROM attempts WHERE user_id = ?",
            ):
                db._execute(sql, (uid,))
            storage.delete_prefix(storage.STASH_PREFIX + uid + "/")
        for slug in self.SLUGS:
            db._execute(
                "DELETE FROM attempts WHERE quiz_id IN"
                " (SELECT id FROM quizzes WHERE subject = ?)",
                (slug,),
            )
            for tbl, col in (
                ("quizzes", "subject"),
                ("materials", "slug"),
                ("subject_codes", "slug"),
                ("memberships", "slug"),
            ):
                db._execute(f"DELETE FROM {tbl} WHERE {col} = ?", (slug,))
            storage.delete_prefix(storage.material_prefix(slug))
        for uid in (self.UID, self.OTHER):
            db._execute("DELETE FROM courses WHERE user_id = ?", (uid,))
            db._execute("DELETE FROM users WHERE id = ?", (uid,))

    def _count(self, table, column, value):
        row = db._query_one(
            f"SELECT COUNT(*) AS n FROM {table} WHERE {column} = ?", (value,)
        )
        return row["n"]

    def _seed_course_data(self, uid, course):
        code = course["code"]
        slug = courses.course_slug(code)
        note = db.create_note(
            uid, title="Note " + code, body="Body", course_id=course["id"], slug=slug
        )
        session = db.create_session(
            uid, duration_minutes=25, course_id=course["id"], slug=slug
        )
        event = planner.create_event(
            uid, title="Event " + code, type="class", course_id=course["id"],
            start="2026-10-01T09:00", duration_minutes=60,
        )
        deadline = planner.create_deadline(
            uid, title="Deadline " + code, type="exam", due_date="2026-11-01",
            weight="50", estimated_hours="8", course_id=course["id"],
        )
        task = planner.add_task(
            uid, deadline_id=deadline["id"], course_id=course["id"],
            title="Task " + code, due_date="2026-10-20", estimated_minutes=60,
        )
        quiz = db.create_personal_quiz(uid, slug, "Quiz " + code, 10, [{"q": "Q?"}])

        stash_key = storage.stash_key(uid, "doc-" + course["id"], "pdf")
        storage.save(stash_key, b"%PDF-1.4 test", user_id=uid, filename="source.pdf")
        doc = stash_repository.create_document(
            uid,
            title="Stash " + code,
            original_filename="source.pdf",
            file_type="pdf",
            file_size_bytes=13,
            storage_key=stash_key,
            file_sha256="sha-" + course["id"],
            course_id=course["id"],
        )
        section_id = "sec-" + doc["id"]
        card_id = "card-" + doc["id"]
        db._execute(
            "INSERT INTO stash_sections (id, document_id, title) VALUES (?,?,?)",
            (section_id, doc["id"], "Section"),
        )
        db._execute(
            "INSERT INTO stash_chunks (id, document_id, section_id, text) VALUES (?,?,?,?)",
            ("chk-" + doc["id"], doc["id"], section_id, "text"),
        )
        db._execute(
            "INSERT INTO stash_cards (id, document_id, section_id, position,"
            " card_type, title, body, content_hash) VALUES (?,?,?,?,?,?,?,?)",
            (card_id, doc["id"], section_id, 0, "concept", "Card", "Body", "hash"),
        )
        db._execute(
            "INSERT INTO stash_progress (id, user_id, document_id) VALUES (?,?,?)",
            ("prog-" + doc["id"], uid, doc["id"]),
        )
        db._execute(
            "INSERT INTO stash_jobs (id, document_id) VALUES (?,?)",
            ("job-" + doc["id"], doc["id"]),
        )
        db._execute(
            "INSERT INTO stash_card_states (id, user_id, card_id) VALUES (?,?,?)",
            ("state-" + doc["id"], uid, card_id),
        )
        db._execute(
            "INSERT INTO stash_highlights (id, user_id, card_id, field) VALUES (?,?,?,?)",
            ("hl-" + doc["id"], uid, card_id, "body"),
        )
        db._execute(
            "INSERT INTO stash_notes (id, user_id, card_id, content) VALUES (?,?,?,?)",
            ("sn-" + doc["id"], uid, card_id, "My note"),
        )
        db._execute(
            "INSERT INTO academic_resources (id, user_id, connection_id,"
            " google_file_id, title, course_id, course_code) VALUES (?,?,?,?,?,?,?)",
            ("res-" + course["id"], uid, "conn-1", "gfile-" + course["id"],
             "Slides", course["id"], code),
        )
        db._execute(
            "INSERT INTO drive_folders (id, user_id, connection_id, google_folder_id,"
            " folder_name, folder_type, course_id, course_code)"
            " VALUES (?,?,?,?,?,?,?,?)",
            ("fold-" + course["id"], uid, "conn-1", "gfolder-" + course["id"],
             "Folder", "course", course["id"], code),
        )
        db.add_member(slug, uid)
        material_key = storage.material_key(slug, "handout.pdf")
        db.add_material(slug, "handout.pdf", uid)
        storage.save(material_key, b"handout", user_id=uid, filename="handout.pdf")
        legacy_quiz_id = "lq-" + course["id"]
        db._execute(
            "INSERT INTO quizzes (id, subject, title) VALUES (?,?,?)",
            (legacy_quiz_id, slug, "Legacy quiz"),
        )
        db._execute(
            "INSERT INTO attempts (id, quiz_id, user_id, score, total) VALUES (?,?,?,?,?)",
            ("att-" + course["id"], legacy_quiz_id, uid, 3, 5),
        )
        db.get_subject_code(slug)
        db.update_user(uid, {"courses_json": json.dumps([code])})
        return {
            "slug": slug,
            "note": note["id"],
            "session": session["id"],
            "event": event["id"],
            "deadline": deadline["id"],
            "task": task["id"],
            "quiz": quiz["id"],
            "doc": doc["id"],
            "section": section_id,
            "card": card_id,
            "stash_key": stash_key,
            "material_key": material_key,
            "legacy_quiz": legacy_quiz_id,
        }

    def _scalar(self, sql, params=()):
        return db._query_one("SELECT COUNT(*) AS n FROM (" + sql + ")", params)["n"]

    def _assert_course_data_gone(self, uid, data, course):
        slug = data["slug"]
        course_id = course["id"]
        code = course["code"]
        self.assertEqual(
            self._scalar(
                "SELECT 1 FROM notes WHERE user_id = ? AND (course_id = ? OR slug = ?)",
                (uid, course_id, slug),
            ),
            0,
        )
        self.assertEqual(
            self._scalar(
                "SELECT 1 FROM sessions WHERE user_id = ? AND (course_id = ? OR slug = ?)",
                (uid, course_id, slug),
            ),
            0,
        )
        self.assertEqual(self._count("planner_events", "course_id", course_id), 0)
        self.assertEqual(self._count("planner_deadlines", "course_id", course_id), 0)
        self.assertEqual(self._count("planner_tasks", "course_id", course_id), 0)
        self.assertEqual(
            self._scalar(
                "SELECT 1 FROM personal_quizzes WHERE user_id = ? AND subject_slug = ?",
                (uid, slug),
            ),
            0,
        )
        self.assertEqual(
            self._scalar(
                "SELECT 1 FROM stash_documents WHERE user_id = ? AND course_id = ?",
                (uid, course_id),
            ),
            0,
        )
        self.assertEqual(self._count("stash_sections", "document_id", data["doc"]), 0)
        self.assertEqual(self._count("stash_chunks", "document_id", data["doc"]), 0)
        self.assertEqual(self._count("stash_cards", "document_id", data["doc"]), 0)
        self.assertEqual(self._count("stash_progress", "document_id", data["doc"]), 0)
        self.assertEqual(self._count("stash_jobs", "document_id", data["doc"]), 0)
        self.assertEqual(self._count("stash_card_states", "card_id", data["card"]), 0)
        self.assertEqual(self._count("stash_highlights", "card_id", data["card"]), 0)
        self.assertEqual(self._count("stash_notes", "card_id", data["card"]), 0)
        self.assertEqual(
            self._scalar(
                "SELECT 1 FROM academic_resources WHERE user_id = ?"
                " AND (course_id = ? OR course_code = ?)",
                (uid, course_id, code),
            ),
            0,
        )
        self.assertEqual(
            self._scalar(
                "SELECT 1 FROM drive_folders WHERE user_id = ?"
                " AND (course_id = ? OR course_code = ?)",
                (uid, course_id, code),
            ),
            0,
        )
        self.assertEqual(
            self._scalar(
                "SELECT 1 FROM memberships WHERE user_id = ? AND slug = ?",
                (uid, slug),
            ),
            0,
        )
        self.assertEqual(self._count("materials", "slug", slug), 0)
        self.assertEqual(self._count("quizzes", "subject", slug), 0)
        self.assertEqual(self._count("attempts", "quiz_id", data["legacy_quiz"]), 0)
        self.assertEqual(self._count("subject_codes", "slug", slug), 0)
        self.assertIsNone(storage.load(data["stash_key"]))
        self.assertIsNone(storage.load(data["material_key"]))

    def test_delete_course_purges_course_owned_rows_and_blobs(self):
        target = courses.upsert_course(self.UID, "ZZT 901")
        sibling = courses.upsert_course(self.UID, "ZZT 902")
        foreign = courses.upsert_course(self.OTHER, "ZZB 111")
        data = self._seed_course_data(self.UID, target)
        sibling_data = self._seed_course_data(self.UID, sibling)
        foreign_data = self._seed_course_data(self.OTHER, foreign)
        # Keep only the target course's onboarding entry to verify it is removed.
        db.update_user(self.UID, {"courses_json": json.dumps([target["code"]])})

        self.assertTrue(courses.delete_course(self.UID, target["id"]))

        self.assertIsNone(courses.get_course(self.UID, target["id"]))
        self._assert_course_data_gone(self.UID, data, target)

        # Sibling and other users' data are untouched.
        self.assertIsNotNone(courses.get_course(self.UID, sibling["id"]))
        self.assertIsNotNone(courses.get_course(self.OTHER, foreign["id"]))
        for uid, kept in ((self.UID, sibling_data), (self.OTHER, foreign_data)):
            self.assertEqual(self._count("notes", "user_id", uid), 1)
            self.assertEqual(self._count("sessions", "user_id", uid), 1)
            self.assertEqual(self._count("planner_events", "user_id", uid), 1)
            self.assertEqual(self._count("planner_deadlines", "user_id", uid), 1)
            self.assertEqual(self._count("planner_tasks", "user_id", uid), 1)
            self.assertEqual(self._count("personal_quizzes", "user_id", uid), 1)
            self.assertEqual(self._count("stash_documents", "user_id", uid), 1)
            self.assertEqual(self._count("academic_resources", "user_id", uid), 1)
            self.assertEqual(self._count("drive_folders", "user_id", uid), 1)
            self.assertEqual(self._count("materials", "slug", kept["slug"]), 1)
            self.assertEqual(self._count("quizzes", "subject", kept["slug"]), 1)
            self.assertEqual(self._count("subject_codes", "slug", kept["slug"]), 1)
            self.assertIsNotNone(storage.load(kept["stash_key"]))
            self.assertIsNotNone(storage.load(kept["material_key"]))
        remaining_codes = json.loads(db.get_user(self.UID)["courses_json"] or "[]")
        self.assertNotIn(target["code"], remaining_codes)
        # Deleting again is a no-op.
        self.assertFalse(courses.delete_course(self.UID, target["id"]))

    def test_deleting_duplicate_course_keeps_shared_subject_materials(self):
        mine = courses.upsert_course(self.UID, "ZZT 901", title="Mine")
        theirs = courses.upsert_course(self.OTHER, "ZZT 901", title="Theirs")
        data = self._seed_course_data(self.UID, mine)
        their_note = db.create_note(
            self.OTHER, title="Their note", course_id=theirs["id"], slug=data["slug"]
        )
        their_event = planner.create_event(
            self.OTHER, title="Their event", type="class",
            course_id=theirs["id"], start="2026-10-02T09:00", duration_minutes=60,
        )

        self.assertTrue(courses.delete_course(self.UID, mine["id"]))

        self.assertIsNone(courses.get_course(self.UID, mine["id"]))
        self.assertIsNotNone(courses.get_course(self.OTHER, theirs["id"]))
        # Private data belonging to the deleter's course is still removed.
        self.assertEqual(self._count("notes", "user_id", self.UID), 0)
        self.assertEqual(self._count("sessions", "user_id", self.UID), 0)
        self.assertEqual(self._count("stash_documents", "user_id", self.UID), 0)
        self.assertEqual(self._count("academic_resources", "user_id", self.UID), 0)
        self.assertEqual(self._count("personal_quizzes", "user_id", self.UID), 0)
        self.assertIsNone(storage.load(data["stash_key"]))
        # The classmate's shared subject data and own rows survive.
        self.assertEqual(self._count("materials", "slug", data["slug"]), 1)
        self.assertIsNotNone(storage.load(data["material_key"]))
        self.assertEqual(self._count("quizzes", "subject", data["slug"]), 1)
        self.assertEqual(self._count("attempts", "user_id", self.UID), 1)
        self.assertEqual(self._count("subject_codes", "slug", data["slug"]), 1)
        db._execute("DELETE FROM notes WHERE id = ?", (their_note["id"],))
        db._execute("DELETE FROM planner_events WHERE id = ?", (their_event["id"],))

    def test_courses_delete_route_purges_data_and_reports_permanent_delete(self):
        from app import app

        app.config["TESTING"] = True
        client = app.test_client()
        with client.session_transaction() as s:
            s["user_id"] = self.UID
            s["user_name"] = "Cascade User"

        course = courses.upsert_course(self.UID, "ZZT 903")
        data = self._seed_course_data(self.UID, course)

        page = client.get("/courses").data.decode()
        self.assertIn("Delete this course permanently?", page)

        r = client.post("/courses/" + course["id"] + "/delete", follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Course and all of its course data were permanently deleted.", r.data.decode())
        self.assertIsNone(courses.get_course(self.UID, course["id"]))
        self._assert_course_data_gone(self.UID, data, course)

    def test_delete_user_removes_courses_and_planner_rows(self):
        course = courses.upsert_course(self.UID, "ZZT 903")
        data = self._seed_course_data(self.UID, course)
        db.delete_user(self.UID)

        self.assertIsNone(db.get_user(self.UID))
        self.assertEqual(self._count("courses", "user_id", self.UID), 0)
        self.assertEqual(self._count("planner_events", "user_id", self.UID), 0)
        self.assertEqual(self._count("planner_deadlines", "user_id", self.UID), 0)
        self.assertEqual(self._count("planner_tasks", "user_id", self.UID), 0)
        self.assertEqual(self._count("personal_quizzes", "user_id", self.UID), 0)
        self.assertEqual(self._count("notes", "user_id", self.UID), 0)
        self.assertEqual(self._count("sessions", "user_id", self.UID), 0)
        self.assertEqual(self._count("stash_documents", "user_id", self.UID), 0)
        self.assertIsNone(storage.load(data["stash_key"]))
        # Shared subject material is not private to the account and survives.
        self.assertEqual(self._count("materials", "slug", data["slug"]), 1)


if __name__ == "__main__":
    unittest.main()