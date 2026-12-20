"""Tests for the EXAMINTEL Agents section.

Covers the deterministic core (extraction, forecasting, grading, planning),
repository scoping, and the page/API routes end-to-end via Flask's test
client. AI is never called; the worker is disabled.
"""

import io
import json
import os
import sys
import tempfile
import unittest

os.environ.setdefault("EXAMINTEL_DISABLE_WORKER", "1")
os.environ.setdefault("STASH_DISABLE_WORKER", "1")
os.environ.setdefault("DATABASE_PATH", os.path.join(tempfile.mkdtemp(), "examintel-test.db"))

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import db  # noqa: E402

db.init_db()

from app import app  # noqa: E402
from examintel import analysis, config, repository as repo, services  # noqa: E402


LECTURE = """LECTURE NOTES
Supervised learning uses labelled data to train a model.
Regression predicts a continuous value from input features.
Classification predicts a discrete class label for an observation.
Model evaluation measures how well a trained model generalises to new data.
"""

EXAM = """PAST EXAMINATION 2024
1. Define supervised learning. [5 marks]
a) Explain regression with a simple example.
b) Describe classification and give one use case.
2. Discuss the differences between regression and classification. [10 marks]
3. Calculate the mean squared error for the given predictions. [8 marks]
4. Explain how model evaluation is used in practice. [7 marks]
"""


class ExamIntelAnalysisTest(unittest.TestCase):
    def test_detect_kind_and_years(self):
        self.assertEqual(analysis.detect_kind("STA101-final-exam-2024.pdf"), "past_exam")
        self.assertEqual(analysis.detect_kind("lecture-week-3.pptx"), "lecture")
        self.assertEqual(analysis.find_years("PAST EXAMINATION 2024"), "2024")

    def test_extract_questions_and_categories(self):
        docs = [{"id": "d1", "kind": "past_exam", "text_content": EXAM, "exam_year": ""}]
        questions = analysis.extract_questions(docs)
        self.assertTrue(len(questions) >= 4)
        categories = {q["category"] for q in questions}
        self.assertIn("Explain", categories)
        self.assertIn("Calculate", categories)
        self.assertTrue(any(q["exam_year"] == "2024" for q in questions))
        self.assertTrue(any(q["marks"] > 0 for q in questions))

    def test_forecast_is_traceable_and_bounded(self):
        docs = [
            {"id": "d1", "kind": "lecture", "text_content": LECTURE, "filename": "notes.txt"},
            {"id": "d2", "kind": "past_exam", "text_content": EXAM, "filename": "exam.txt"},
        ]
        topics = analysis.extract_topics(docs, "Explain supervised learning")
        questions = analysis.map_questions_to_topics(analysis.extract_questions(docs), topics)
        items = analysis.forecast(topics, questions, docs, "Explain supervised learning")
        self.assertTrue(items)
        self.assertTrue(all(0 <= item["score"] <= 0.99 for item in items))
        self.assertTrue(all(item["reasoning"] for item in items))
        self.assertTrue(all(item["evidence"] for item in items))
        # No probability field is produced.
        self.assertTrue(all("probability" not in item for item in items))

    def test_grade_answer_partial_credit(self):
        question = {
            "marks": 10,
            "rubric": ["continuous value", "input features", "example"],
            "model_answer": "Regression predicts a continuous value from input features.",
        }
        bad = analysis.grade_answer(question, "")
        good = analysis.grade_answer(question, "Regression predicts a continuous value from input features. For example predicting house prices.")
        mid = analysis.grade_answer(question, "Regression predicts a continuous value.")
        self.assertEqual(bad["score"], 0)
        self.assertGreater(good["score"], mid["score"])
        self.assertGreater(mid["score"], 0)
        self.assertTrue(bad["improvements"])

    def test_empty_sources_produce_empty_analysis(self):
        result = analysis.analyse([], "")
        self.assertEqual(result["topics"], [])
        self.assertEqual(result["questions"], [])


class ExamIntelRepositoryTest(unittest.TestCase):
    def setUp(self):
        self.uid = "u1"
        self.other = "u2"
        self.ws = repo.create_workspace(self.uid, {"title": "Stats", "code": "STA101"})

    def test_workspace_scoping(self):
        self.assertIsNone(repo.get_workspace(self.other, self.ws["id"]))
        self.assertEqual(repo.list_workspaces(self.other), [])

    def test_document_round_trip(self):
        doc = repo.add_document(self.uid, self.ws["id"], {
            "filename": "notes.txt", "kind": "lecture", "text_content": LECTURE,
            "status": "ready", "size_bytes": 12, "sha256": "abc", "meta": {"units": 1},
        })
        fetched = repo.get_document(self.uid, doc["id"])
        self.assertEqual(fetched["filename"], "notes.txt")
        self.assertIsNone(repo.get_document(self.other, doc["id"]))


class ExamIntelRouteTest(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        self.uid = "route-user"
        with self.client.session_transaction() as sess:
            sess["user_id"] = self.uid

    def _upload(self, workspace_id, name, kind, text):
        return self.client.post(
            f"/agents/workspace/{workspace_id}/documents",
            data={"file": (io.BytesIO(text.encode("utf-8")), name), "kind": kind},
            content_type="multipart/form-data",
            follow_redirects=True,
        )

    def test_agents_home_renders(self):
        resp = self.client.get("/agents")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"EXAMINTEL", resp.data)

    def test_end_to_end_workspace_flow(self):
        resp = self.client.post("/agents/workspaces", data={
            "title": "Route Stats", "code": "STA101",
            "objectives": "Explain supervised learning",
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        ws = repo.list_workspaces(self.uid)[0]
        wid = ws["id"]

        self.assertEqual(self._upload(wid, "notes.txt", "lecture", LECTURE).status_code, 200)
        self.assertEqual(self._upload(wid, "exam.txt", "past_exam", EXAM).status_code, 200)

        job = repo.add_job(self.uid, wid, "analysis", {"use_ai": False})
        services.run_analysis(self.uid, wid, job["id"], use_ai=False)
        job2 = repo.add_job(self.uid, wid, "forecast", {})
        services.run_forecast(self.uid, wid, job2["id"])

        for path in [
            f"/agents/workspace/{wid}",
            f"/agents/workspace/{wid}/documents",
            f"/agents/workspace/{wid}/analysis",
            f"/agents/workspace/{wid}/exams",
            f"/agents/workspace/{wid}/forecast",
            f"/agents/workspace/{wid}/questions",
            f"/agents/workspace/{wid}/revision",
            f"/agents/workspace/{wid}/reports",
        ]:
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, path)

        overview = self.client.get(f"/api/examintel/workspaces/{wid}/overview")
        self.assertEqual(overview.status_code, 200)
        payload = json.loads(overview.data)
        self.assertGreaterEqual(payload["topics"], 1)
        self.assertGreaterEqual(payload["questions"], 1)

        export = self.client.get(f"/api/examintel/export/{wid}")
        self.assertEqual(export.status_code, 200)
        exported = json.loads(export.data)
        self.assertEqual(exported["workspace"]["id"], wid)
        self.assertIn("model_version", exported)

    def test_api_requires_auth(self):
        anon = app.test_client()
        resp = anon.get("/api/examintel/workspaces/nope/overview")
        self.assertEqual(resp.status_code, 401)

    def test_user_cannot_read_other_workspace(self):
        other_ws = repo.create_workspace("someone-else", {"title": "Secret"})
        resp = self.client.get(f"/api/examintel/workspaces/{other_ws['id']}/overview")
        self.assertEqual(resp.status_code, 404)


if __name__ == "__main__":
    unittest.main()
