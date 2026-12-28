"""Focused tests for Google Drive security boundaries."""

import os
import sys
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


if __name__ == "__main__":
    unittest.main()
