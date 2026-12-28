"""Focused tests for Google Drive security boundaries."""

import os
import sys
import types
import unittest
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import google_drive


class GoogleDriveSecurityTest(unittest.TestCase):
    def test_token_encryption_rejects_missing_or_known_default_secret(self):
        with mock.patch.dict(
            os.environ,
            {
                "GOOGLE_TOKEN_ENCRYPTION_KEY": "",
                "SECRET_KEY": "study-planner-dev-secret",
            },
            clear=False,
        ):
            with self.assertRaisesRegex(RuntimeError, "requires a strong"):
                google_drive.encrypt_token("refresh-token")

    def test_token_encryption_round_trips_with_explicit_key(self):
        with mock.patch.dict(
            os.environ,
            {
                "GOOGLE_TOKEN_ENCRYPTION_KEY": "x" * 48,
                "SECRET_KEY": "s" * 48,
            },
            clear=False,
        ):
            encrypted = google_drive.encrypt_token("refresh-token")
            self.assertNotEqual(encrypted, "refresh-token")
            self.assertEqual(google_drive.decrypt_token(encrypted), "refresh-token")

    def test_dedicated_token_key_does_not_replace_flask_secret(self):
        with mock.patch.dict(
            os.environ,
            {
                "GOOGLE_TOKEN_ENCRYPTION_KEY": "x" * 48,
                "SECRET_KEY": "study-planner-dev-secret",
            },
            clear=False,
        ):
            with self.assertRaises(RuntimeError):
                google_drive.encrypt_token("refresh-token")

    def test_drive_configuration_requires_a_strong_encryption_secret(self):
        with (
            mock.patch.object(google_drive, "client_id", return_value="client-id"),
            mock.patch.object(google_drive, "client_secret", return_value="client-secret"),
            mock.patch.dict(
                os.environ,
                {
                    "GOOGLE_TOKEN_ENCRYPTION_KEY": "",
                    "SECRET_KEY": "study-planner-dev-secret",
                },
                clear=False,
            ),
        ):
            self.assertFalse(google_drive.configured())

    def test_upload_allowlist_rejects_active_html_and_svg(self):
        self.assertFalse(google_drive.allowed_upload("payload.html", "text/html"))
        self.assertFalse(google_drive.allowed_upload("payload.svg", "image/svg+xml"))
        self.assertTrue(google_drive.allowed_upload("notes.txt", "text/plain"))
        self.assertTrue(google_drive.allowed_upload("slides.pdf", "application/pdf"))

    def test_preview_rejects_active_svg_content(self):
        with (
            mock.patch.object(
                google_drive,
                "get_resource",
                return_value={"google_file_id": "drive-file", "mime_type": "image/svg+xml"},
            ),
            mock.patch.object(
                google_drive,
                "get_connection",
                return_value={"status": "connected"},
            ),
            mock.patch.object(google_drive, "get_access_token", return_value="access"),
            mock.patch.object(
                google_drive,
                "drive_get",
                return_value={"mimeType": "image/svg+xml"},
            ),
        ):
            with self.assertRaises(google_drive.DriveError) as raised:
                google_drive.preview_resource("user-1", "resource-1")
        self.assertEqual(raised.exception.status, 415)

    def test_account_switch_requires_a_new_refresh_token(self):
        existing = {
            "google_account_id": "old-account",
            "encrypted_refresh_token": "old-token",
        }
        with (
            mock.patch.object(google_drive, "get_connection", return_value=existing),
            mock.patch.object(google_drive.db, "_conn_context") as conn_context,
        ):
            with self.assertRaises(google_drive.DriveError) as raised:
                google_drive.upsert_connection(
                    "user-1",
                    google_account_id="new-account",
                    google_email="new@example.com",
                )
        self.assertEqual(raised.exception.status, 409)
        conn_context.assert_not_called()

    def test_resource_lookup_is_scoped_to_the_owner(self):
        with mock.patch.object(google_drive.db, "_query_one", return_value=None) as query:
            result = google_drive.get_resource("owner-2", "resource-1")
        self.assertIsNone(result)
        query.assert_called_once_with(
            "SELECT * FROM academic_resources WHERE id=? AND user_id=?",
            ("resource-1", "owner-2"),
        )

    def test_drive_mutation_rejects_missing_csrf_token(self):
        import app as app_mod

        client = app_mod.app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = "csrf-user"
        with mock.patch.object(google_drive, "disconnect_connection") as disconnect:
            response = client.post("/settings/google-drive/disconnect")
        self.assertEqual(response.status_code, 400)
        disconnect.assert_not_called()

    def test_oauth_callback_rejects_unmatched_state(self):
        import app as app_mod

        client = app_mod.app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = "oauth-user"
            session["gdrive_state"] = "expected-state"
            session["gdrive_verifier"] = "verifier"
            session["gdrive_user_id"] = "oauth-user"
        with mock.patch.object(google_drive, "exchange_code") as exchange:
            response = client.get(
                "/oauth/google-drive/callback?state=attacker-state&code=authorization-code"
            )
        self.assertEqual(response.status_code, 302)
        exchange.assert_not_called()


class _FakeResp:
    def __init__(self, status_code=200, json_data=None, headers=None, content=None):
        self.status_code = status_code
        self._json = json_data if json_data is not None else {}
        self.headers = headers or {}
        self.text = "" if content is not None else __import__("json").dumps(self._json)
        self.content = content if content is not None else self.text.encode("utf-8")

    def json(self):
        return self._json


class _FakeUpload:
    def __init__(self, filename, mimetype, data):
        self.filename = filename
        self.mimetype = mimetype
        self._data = data

    def read(self):
        return self._data


class GoogleDriveUploadReliabilityTest(unittest.TestCase):
    def test_mime_resolution_handles_octet_stream_parameters_and_odf(self):
        self.assertEqual(
            google_drive.resolve_upload_mime_type("notes.md", "application/octet-stream"),
            "text/markdown",
        )
        self.assertEqual(
            google_drive.resolve_upload_mime_type("notes.pdf", ""),
            "application/pdf",
        )
        self.assertEqual(
            google_drive.resolve_upload_mime_type("data.csv", "text/csv; charset=utf-8"),
            "text/csv",
        )
        self.assertTrue(google_drive.allowed_upload("essay.odt", "application/vnd.oasis.opendocument.text"))
        self.assertTrue(google_drive.allowed_upload("sheet.ods", "application/vnd.oasis.opendocument.spreadsheet"))
        self.assertTrue(google_drive.allowed_upload("slides.odp", "application/vnd.oasis.opendocument.presentation"))
        self.assertTrue(google_drive.allowed_upload("notes.markdown", "text/markdown"))
        self.assertTrue(google_drive.allowed_upload("recording.mp4", "audio/mp4"))

    def test_mime_resolution_still_blocks_active_and_unknown_types(self):
        self.assertFalse(google_drive.allowed_upload("payload.html", "text/html"))
        self.assertFalse(google_drive.allowed_upload("payload.svg", "image/svg+xml"))
        # Renaming active HTML content to a .pdf extension must not bypass MIME check.
        self.assertFalse(google_drive.allowed_upload("payload.pdf", "text/html"))
        self.assertFalse(google_drive.allowed_upload("tool.exe", "application/octet-stream"))
        self.assertFalse(google_drive.allowed_upload("script.py", "text/plain"))

    def test_upload_resource_uses_canonical_mime_for_octet_stream(self):
        folder = {
            "id": "cat-folder",
            "academic_year": "2025/2026",
            "semester": "General",
            "course_code": "DCIT 204",
            "category": "Lecture Notes",
        }
        meta = {"id": "gfile-1", "name": "notes.md", "mimeType": "text/markdown", "size": "5"}
        with (
            mock.patch.object(google_drive, "get_connection", return_value={"id": "conn-1", "status": "connected"}),
            mock.patch.object(google_drive, "get_access_token", return_value="access"),
            mock.patch.object(google_drive, "ensure_course_category_folder", return_value=folder),
            mock.patch.object(google_drive, "drive_upload_bytes", return_value=meta) as upload_bytes,
            mock.patch.object(google_drive, "upsert_resource", return_value={"id": "res-1"}) as upsert,
        ):
            res = google_drive.upload_resource(
                "user-1",
                course={"id": "c1", "code": "DCIT 204", "term": "2025/2026"},
                file_storage=_FakeUpload("notes.md", "application/octet-stream", b"hello"),
                category="Lecture Notes",
            )
        self.assertEqual(res, {"id": "res-1"})
        self.assertEqual(upload_bytes.call_args.kwargs["mime_type"], "text/markdown")
        self.assertEqual(upsert.call_args.kwargs["source"], "uploaded")

    def test_upload_resource_recovers_once_from_stale_folder_404(self):
        folder = {
            "id": "cat-folder-new",
            "academic_year": "General",
            "semester": "General",
            "course_code": "DCIT 204",
            "category": "Other Resources",
        }
        missing = google_drive.DriveError("The Google Drive file or folder was not found.", status=404, code="not_found")
        with (
            mock.patch.object(google_drive, "get_connection", return_value={"id": "conn-1", "status": "connected"}),
            mock.patch.object(google_drive, "get_access_token", return_value="access"),
            mock.patch.object(
                google_drive,
                "ensure_course_category_folder",
                side_effect=[missing, folder],
            ) as ensure_folder,
            mock.patch.object(
                google_drive,
                "drive_upload_bytes",
                return_value={"id": "gfile-2", "name": "a.pdf"},
            ) as upload_bytes,
            mock.patch.object(google_drive, "_clear_cached_child_folders") as clear_cache,
            mock.patch.object(google_drive, "upsert_resource", return_value={"id": "res-2"}),
        ):
            res = google_drive.upload_resource(
                "user-1",
                course={"id": "c1", "code": "DCIT 204"},
                file_storage=_FakeUpload("a.pdf", "application/pdf", b"%PDF-1.4"),
                category="Other Resources",
            )
        self.assertEqual(res, {"id": "res-2"})
        clear_cache.assert_called_once_with("user-1")
        self.assertEqual(ensure_folder.call_count, 2)
        self.assertEqual(upload_bytes.call_count, 1)
        self.assertEqual(upload_bytes.call_args.kwargs["parent_id"], "cat-folder-new")

    def test_large_file_upload_uses_resumable_chunks_with_retry(self):
        content = b"0123456789abcdef" * 37500  # 600,000 bytes
        received = {}
        put_calls = []

        def fake_post(url, headers=None, params=None, json=None, timeout=None):
            self.assertEqual(params.get("uploadType"), "resumable")
            self.assertEqual(headers.get("X-Upload-Content-Length"), str(len(content)))
            return _FakeResp(200, headers={"Location": "https://upload.example/session-123"}, content=b"")

        def fake_put(url, headers=None, data=None, timeout=None):
            put_calls.append((headers.get("Content-Range"), len(data)))
            cr = headers.get("Content-Range")
            if cr == f"bytes 0-262143/{len(content)}" and sum(1 for x in put_calls if x[0] == cr) == 1:
                # Simulate a transient server failure on the first try of chunk 1.
                return _FakeResp(500, json_data={"error": {"message": "Internal error"}})
            start, end_total = cr.split(" ")[1].split("/")
            start_s, end_s = start.split("-")
            end = int(end_s)
            received_range = (int(start_s), end)
            for idx in range(int(start_s), end + 1):
                received[idx] = data[idx - int(start_s)]
            if end < len(content) - 1:
                return _FakeResp(308, headers={"Range": f"bytes=0-{end}"}, content=b"")
            return _FakeResp(
                200,
                json_data={"id": "big-file-1", "name": "big.pdf", "mimeType": "application/pdf", "size": str(len(content))},
            )

        class _ReqExc(Exception):
            pass

        fake_requests = types.SimpleNamespace(
            RequestException=_ReqExc,
            post=mock.Mock(side_effect=fake_post),
            put=mock.Mock(side_effect=fake_put),
            request=mock.Mock(),
        )
        with (
            mock.patch.object(google_drive, "RESUMABLE_UPLOAD_THRESHOLD", 1000),
            mock.patch.object(google_drive, "RESUMABLE_CHUNK_BYTES", 262144),
            mock.patch.object(google_drive.time, "sleep", return_value=None),
            mock.patch.object(google_drive, "requests", fake_requests),
        ):
            post = fake_requests.post
            put = fake_requests.put
            result = google_drive.drive_upload_bytes(
                "access",
                filename="big.pdf",
                content=content,
                mime_type="application/pdf",
                parent_id="folder-1",
            )

        self.assertEqual(result["id"], "big-file-1")
        post.assert_called_once()
        self.assertEqual(put.call_count, 4)  # 1 transient failure + 3 chunks
        reconstructed = bytes(received[i] for i in range(len(content)))
        self.assertEqual(reconstructed, content)
        self.assertEqual(put_calls[-1][0], f"bytes 524288-599999/{len(content)}")

    def test_small_file_upload_still_uses_multipart(self):
        with mock.patch.object(google_drive, "drive_request", return_value={"id": "small-1"}) as req:
            result = google_drive.drive_upload_bytes(
                "access",
                filename="small.pdf",
                content=b"tiny",
                mime_type="application/pdf",
                parent_id="folder-1",
            )
        self.assertEqual(result, {"id": "small-1"})
        req.assert_called_once()
        self.assertEqual(req.call_args.kwargs["params"]["uploadType"], "multipart")

    def test_drive_storage_quota_error_is_clear_and_does_not_request_reauth(self):
        fake = _FakeResp(
            403,
            json_data={
                "error": {
                    "message": "The user's Drive storage quota has been exceeded.",
                    "errors": [{"reason": "storageQuotaExceeded"}],
                }
            },
        )
        class _ReqExc(Exception):
            pass

        fake_requests = types.SimpleNamespace(RequestException=_ReqExc, request=mock.Mock(return_value=fake))
        with mock.patch.object(google_drive, "requests", fake_requests):
            with self.assertRaises(google_drive.DriveError) as ctx:
                google_drive.drive_request("GET", "https://example.invalid", "access")
        self.assertFalse(ctx.exception.reauth)
        self.assertIn("storage is full", str(ctx.exception))

    def test_expired_refresh_token_marks_connection_reauth_required(self):
        expired = google_drive.DriveError(
            "Token has been expired or revoked.", status=400, code="invalid_grant", reauth=True
        )
        with (
            mock.patch.object(
                google_drive,
                "get_connection",
                return_value={"status": "connected", "encrypted_refresh_token": "enc"},
            ),
            mock.patch.object(google_drive, "_get_refresh_token", return_value="rt"),
            mock.patch.object(google_drive, "refresh_access_token", side_effect=expired),
            mock.patch.object(google_drive, "mark_connection_status") as mark,
        ):
            with self.assertRaises(google_drive.DriveError) as ctx:
                google_drive.get_access_token("user-1")
        self.assertTrue(ctx.exception.reauth)
        self.assertEqual(ctx.exception.status, 401)
        self.assertIn("Reconnect Google Drive", str(ctx.exception))
        mark.assert_called_once_with("user-1", "reauth_required", "Token has been expired or revoked.")

    def test_cached_child_folder_with_wrong_parent_is_dropped(self):
        stale = {"id": "row-1", "google_folder_id": "old-year-folder", "folder_name": "2025", "parent_google_id": "old-root"}
        with mock.patch.object(google_drive.db, "_execute") as execute:
            self.assertIsNone(google_drive._cached_child_folder("user-1", stale, "new-root"))
        execute.assert_called_once()
        self.assertIn("DELETE FROM drive_folders", execute.call_args.args[0])

    def test_drive_upload_route_returns_json_for_413(self):
        import io
        import app as app_mod

        app_mod.app.config["TESTING"] = True
        client = app_mod.app.test_client()
        with client.session_transaction() as s:
            s["user_id"] = "upload-size-user"
            s["_csrf_token"] = "tok"
        oversized = b"x" * (google_drive.MAX_UPLOAD_BYTES + 2 * 1024 * 1024)
        with (
            mock.patch.object(app_mod, "current_user", return_value={"id": "upload-size-user"}),
            mock.patch.object(app_mod, "_drive_auth_guard", return_value=({"id": "conn-1"}, None)),
        ):
            resp = client.post(
                "/api/drive/upload",
                data={"file": (io.BytesIO(oversized), "huge.pdf"), "_csrf_token": "tok"},
                content_type="multipart/form-data",
                headers={"X-CSRF-Token": "tok"},
            )
        self.assertEqual(resp.status_code, 413)
        self.assertTrue(resp.is_json)
        self.assertFalse(resp.get_json().get("ok"))


if __name__ == "__main__":
    unittest.main()
