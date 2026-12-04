import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from Auth import (
    get_credentials,
    load_provider_token,
    remove_provider_token,
    save_provider_token,
)
from assets.DropboxClient import (
    DROPBOX_FILE_MIME,
    DropboxClient,
    download_shared_link,
)


class FakeResponse:
    def __init__(self, chunks, headers=None, url="https://www.dropbox.com/s/example"):
        self.chunks = chunks
        self.headers = headers or {}
        self.url = url
        self.status_code = 200
        self.closed = False

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size):
        yield from self.chunks

    def close(self):
        self.closed = True


class DropboxClientTests(unittest.TestCase):
    def test_search_maps_metadata_entries(self):
        client = object.__new__(DropboxClient)
        client._lock = threading.Lock()
        client._token = {"access_token": "test-token", "expires_at": 9999999999}
        response = Mock()
        response.json.return_value = {
            "matches": [
                {
                    "metadata": {
                        ".tag": "file",
                        "name": "photo.jpg",
                        "path_display": "/photos/photo.jpg",
                        "size": 21,
                    }
                }
            ],
            "has_more": False,
        }

        with patch("assets.DropboxClient.requests.post", return_value=response):
            items = client.search("photo")

        self.assertEqual(items[0]["name"], "photo.jpg")
        self.assertEqual(items[0]["id"], "/photos/photo.jpg")
        self.assertEqual(items[0]["mimeType"], DROPBOX_FILE_MIME)

    def test_list_folder_collects_every_page(self):
        client = object.__new__(DropboxClient)
        client._lock = threading.Lock()
        client._token = {"access_token": "test-token", "expires_at": 9999999999}
        first_page = Mock()
        first_page.json.return_value = {
            "entries": [
                {".tag": "file", "name": "first.txt", "path_display": "/first.txt"}
            ],
            "has_more": True,
            "cursor": "next-page",
        }
        second_page = Mock()
        second_page.json.return_value = {
            "entries": [
                {".tag": "file", "name": "second.txt", "path_display": "/second.txt"}
            ],
            "has_more": False,
        }

        with patch(
            "assets.DropboxClient.requests.post",
            side_effect=[first_page, second_page],
        ) as post:
            items = client.list_folder("/")

        self.assertEqual([item["name"] for item in items], ["first.txt", "second.txt"])
        self.assertIn("/files/list_folder/continue", post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs["json"], {"cursor": "next-page"})

    def test_list_shared_link_folder_collects_every_page(self):
        client = object.__new__(DropboxClient)
        client._lock = threading.Lock()
        client._token = {"access_token": "test-token", "expires_at": 9999999999}
        first_page = Mock()
        first_page.json.return_value = {
            "entries": [
                {".tag": "file", "name": "first.txt", "path_display": "/first.txt"}
            ],
            "has_more": True,
            "cursor": "shared-next-page",
        }
        second_page = Mock()
        second_page.json.return_value = {
            "entries": [
                {".tag": "file", "name": "second.txt", "path_display": "/second.txt"}
            ],
            "has_more": False,
        }

        with patch(
            "assets.DropboxClient.requests.post",
            side_effect=[first_page, second_page],
        ) as post:
            items = client.list_shared_link_folder(
                "https://www.dropbox.com/scl/fo/example?rlkey=abc"
            )

        self.assertEqual([item["name"] for item in items], ["first.txt", "second.txt"])
        self.assertIn("/files/list_folder/continue", post.call_args.args[0])
        self.assertEqual(
            post.call_args.kwargs["json"], {"cursor": "shared-next-page"}
        )

    def test_request_retries_rate_limits_using_retry_after(self):
        client = object.__new__(DropboxClient)
        client._lock = threading.Lock()
        client._token = {"access_token": "test-token", "expires_at": 9999999999}
        first_limited_response = Mock(
            status_code=429, headers={"Retry-After": "0"}
        )
        second_limited_response = Mock(
            status_code=429, headers={"Retry-After": "2"}
        )
        success_response = Mock(status_code=200)

        with patch(
            "assets.DropboxClient.requests.post",
            side_effect=[
                first_limited_response,
                second_limited_response,
                success_response,
            ],
        ) as post, patch("assets.DropboxClient.time.sleep") as sleep:
            response = client._request("https://api.dropboxapi.com/2/files/list_folder")

        self.assertIs(response, success_response)
        self.assertEqual(post.call_count, 3)
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list],
            [0.0, 2.0],
        )

    def test_request_explains_missing_dropbox_scope(self):
        client = object.__new__(DropboxClient)
        client._lock = threading.Lock()
        client._token = {"access_token": "test-token", "expires_at": 9999999999}
        response = Mock(status_code=401)
        response.raise_for_status.side_effect = requests.HTTPError(
            "401 Client Error"
        )
        response.json.return_value = {
            "error_summary": "missing_scope/..",
        }

        with patch("assets.DropboxClient.requests.post", return_value=response):
            with self.assertRaisesRegex(
                RuntimeError,
                "Enable sharing.read and files.content.read.*reconnect Dropbox",
            ):
                client._request(
                    "https://content.dropboxapi.com/2/sharing/get_shared_link_file"
                )

    def test_request_includes_dropbox_unauthorized_error_summary(self):
        client = object.__new__(DropboxClient)
        client._lock = threading.Lock()
        client._token = {"access_token": "test-token", "expires_at": 9999999999}
        response = Mock(status_code=401)
        response.raise_for_status.side_effect = requests.HTTPError(
            "401 Client Error"
        )
        response.json.return_value = {
            "error_summary": "invalid_access_token/..",
        }

        with patch("assets.DropboxClient.requests.post", return_value=response):
            with self.assertRaisesRegex(
                RuntimeError, "invalid_access_token/\\.\\."
            ):
                client._request(
                    "https://content.dropboxapi.com/2/sharing/get_shared_link_file"
                )

    def test_request_includes_dropbox_bad_request_error_summary(self):
        client = object.__new__(DropboxClient)
        client._lock = threading.Lock()
        client._token = {"access_token": "test-token", "expires_at": 9999999999}
        response = Mock(status_code=400)
        response.raise_for_status.side_effect = requests.HTTPError(
            "400 Client Error"
        )
        response.json.return_value = {
            "error_summary": "path/not_found/..",
        }

        with patch("assets.DropboxClient.requests.post", return_value=response):
            with self.assertRaisesRegex(
                RuntimeError,
                "Dropbox rejected the shared-link request: path/not_found/\\.\\.",
            ):
                client._request(
                    "https://content.dropboxapi.com/2/sharing/get_shared_link_file"
                )

    def test_dropbox_authorization_rejects_concurrent_callback_server(self):
        client = object.__new__(DropboxClient)

        with patch("assets.DropboxClient._DROPBOX_AUTH_LOCK") as auth_lock:
            auth_lock.acquire.return_value = False
            with self.assertRaisesRegex(RuntimeError, "already in progress"):
                client._authorize()

        auth_lock.release.assert_not_called()

    def test_download_file_writes_to_destination_and_reports_progress(self):
        client = object.__new__(DropboxClient)
        client._lock = threading.Lock()
        client._token = {"access_token": "test-token", "expires_at": 9999999999}
        response = FakeResponse([b"abc", b"def"], {"Content-Length": "6"})
        progress = []

        with tempfile.TemporaryDirectory() as output_folder:
            with patch("assets.DropboxClient.requests.post", return_value=response):
                result = client.download_file(
                    "/file.txt",
                    "file.txt",
                    output_folder,
                    progress_callback=lambda name, percent: progress.append(percent),
                )

            self.assertEqual(Path(result["path"]).read_bytes(), b"abcdef")
            self.assertEqual(result["status"], "downloaded")
            self.assertEqual(progress[-1], 100)
            self.assertTrue(response.closed)

    def test_lists_shared_folder_entries(self):
        client = object.__new__(DropboxClient)
        client._lock = threading.Lock()
        client._token = {"access_token": "test-token", "expires_at": 9999999999}
        response = Mock()
        response.json.return_value = {
            "entries": [
                {
                    ".tag": "file",
                    "name": "shared.txt",
                    "path_display": "/shared.txt",
                    "size": 12,
                }
            ],
            "has_more": False,
        }

        with patch("assets.DropboxClient.requests.post", return_value=response) as post:
            items = client.list_shared_link_folder(
                "https://www.dropbox.com/scl/fo/example?rlkey=abc"
            )

        self.assertEqual(items[0]["name"], "shared.txt")
        self.assertEqual(items[0]["id"], "/shared.txt")
        self.assertEqual(
            post.call_args.kwargs["json"]["shared_link"]["url"],
            "https://www.dropbox.com/scl/fo/example?rlkey=abc",
        )

    def test_shared_folder_item_without_path_display_uses_relative_path(self):
        client = object.__new__(DropboxClient)
        client._lock = threading.Lock()
        client._token = {"access_token": "test-token", "expires_at": 9999999999}
        response = Mock()
        response.json.return_value = {
            "entries": [
                {
                    ".tag": "file",
                    "id": "id:dropbox-file-id",
                    "name": "shared.txt",
                }
            ],
            "has_more": False,
        }

        with patch("assets.DropboxClient.requests.post", return_value=response):
            items = client.list_shared_link_folder(
                "https://www.dropbox.com/scl/fo/example?rlkey=abc",
                "/nested",
            )

        self.assertEqual(items[0]["id"], "/nested/shared.txt")
        self.assertEqual(items[0]["path_display"], "/nested/shared.txt")

    def test_downloads_selected_shared_folder_file(self):
        client = object.__new__(DropboxClient)
        client._lock = threading.Lock()
        client._token = {"access_token": "test-token", "expires_at": 9999999999}
        response = FakeResponse([b"payload"], {"Content-Length": "7"})

        with tempfile.TemporaryDirectory() as output_folder:
            with patch("assets.DropboxClient.requests.post", return_value=response) as post:
                result = client.download_shared_link_file(
                    "https://www.dropbox.com/scl/fo/example?rlkey=abc",
                    "/shared.txt",
                    "shared.txt",
                    output_folder,
                )

            self.assertEqual(Path(result["path"]).read_bytes(), b"payload")
            self.assertIn(
                "/2/sharing/get_shared_link_file",
                post.call_args.args[0],
            )
            self.assertEqual(
                json.loads(post.call_args.kwargs["headers"]["Dropbox-API-Arg"]),
                {
                    "url": "https://www.dropbox.com/scl/fo/example?rlkey=abc",
                    "path": "/shared.txt",
                },
            )

    def test_shared_link_download_adds_download_flag_and_saves_file(self):
        response = FakeResponse(
            [b"payload"],
            {
                "Content-Length": "7",
                "Content-Disposition": 'attachment; filename="shared.txt"',
                "Content-Type": "application/octet-stream",
            },
        )

        with tempfile.TemporaryDirectory() as output_folder:
            with patch("assets.DropboxClient.requests.get", return_value=response) as get:
                result = download_shared_link(
                    "https://www.dropbox.com/s/example?rlkey=abc",
                    output_folder,
                )

            self.assertEqual(Path(result["path"]).read_bytes(), b"payload")
            self.assertEqual(result["name"], "shared.txt")
            self.assertEqual(get.call_args.args[0].split("?")[1], "rlkey=abc&dl=1")

    def test_shared_link_rejects_non_dropbox_urls(self):
        with tempfile.TemporaryDirectory() as output_folder:
            with patch("assets.DropboxClient.requests.get") as get:
                with self.assertRaisesRegex(ValueError, "Dropbox shared link"):
                    download_shared_link("https://example.com/file", output_folder)
                get.assert_not_called()

    def test_shared_token_file_preserves_google_token(self):
        google_token = {"token": "google-access", "refresh_token": "google-refresh"}
        dropbox_token = {"access_token": "dropbox-access", "refresh_token": "dropbox-refresh"}

        with tempfile.TemporaryDirectory() as directory:
            token_path = Path(directory) / "token.json"
            token_path.write_text(json.dumps(google_token), encoding="utf-8")
            with patch("Auth.get_token_path", return_value=token_path):
                save_provider_token("dropbox", dropbox_token)

                self.assertEqual(load_provider_token("google"), google_token)
                self.assertEqual(load_provider_token("dropbox"), dropbox_token)

    def test_signing_out_removes_only_selected_provider_token(self):
        google_token = {"token": "google-access"}
        dropbox_token = {"access_token": "dropbox-access"}

        with tempfile.TemporaryDirectory() as directory:
            token_path = Path(directory) / "token.json"
            with patch("Auth.get_token_path", return_value=token_path):
                save_provider_token("google", google_token)
                save_provider_token("dropbox", dropbox_token)

                remove_provider_token("dropbox")

                self.assertEqual(load_provider_token("google"), google_token)
                self.assertIsNone(load_provider_token("dropbox"))
                self.assertTrue(token_path.exists())

                remove_provider_token("google")
                self.assertFalse(token_path.exists())

    def test_google_switch_requests_account_selection(self):
        credentials = Mock()
        credentials.to_json.return_value = json.dumps({"token": "new-google-token"})
        flow = Mock()
        flow.run_local_server.return_value = credentials

        with patch("Auth.get_credentials_path", return_value=Path("/tmp/credentials.json")):
            with patch(
                "Auth.InstalledAppFlow.from_client_secrets_file",
                return_value=flow,
            ):
                with patch("Auth.save_provider_token") as save_token:
                    result = get_credentials(force_reauth=True)

        self.assertIs(result, credentials)
        self.assertEqual(
            flow.run_local_server.call_args.kwargs["prompt"],
            "select_account",
        )
        self.assertEqual(flow.run_local_server.call_args.kwargs["port"], 0)
        save_token.assert_called_once_with(
            "google", {"token": "new-google-token"}
        )

    def test_migrates_existing_dropbox_token_to_shared_token_file(self):
        token = {
            "app_key": "client-key",
            "access_token": "dropbox-access",
            "refresh_token": "dropbox-refresh",
        }

        with tempfile.TemporaryDirectory() as directory:
            token_path = Path(directory) / "token.json"
            legacy_path = Path(directory) / "dropbox_token.json"
            legacy_path.write_text(json.dumps(token), encoding="utf-8")
            client = object.__new__(DropboxClient)
            client.app_key = "client-key"

            with patch("assets.DropboxClient.get_token_path", return_value=token_path):
                with patch("Auth.get_token_path", return_value=token_path):
                    self.assertEqual(client._load_token(), token)
                    self.assertFalse(legacy_path.exists())
                    self.assertEqual(load_provider_token("dropbox"), token)


if __name__ == "__main__":
    unittest.main()
