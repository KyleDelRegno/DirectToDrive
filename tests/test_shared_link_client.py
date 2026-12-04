import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock, patch

from DriveClient import FOLDER_MIME
from SharedLinkClient import (
    download_shared_items,
    download_shared_link,
    get_shared_link_provider,
    list_shared_link,
)


class SharedLinkClientTests(unittest.TestCase):
    def test_detects_google_drive_and_dropbox_link_hosts(self):
        self.assertEqual(
            get_shared_link_provider("https://drive.google.com/file/d/example/view"),
            "google",
        )
        self.assertEqual(
            get_shared_link_provider("https://www.dropbox.com/s/example/file"),
            "dropbox",
        )

    def test_rejects_non_provider_urls(self):
        with self.assertRaisesRegex(ValueError, "Google Drive or Dropbox"):
            get_shared_link_provider("https://example.com/file")

    def test_downloads_google_file_and_reports_progress(self):
        progress = []

        def fake_download(url, output, progress, **kwargs):
            output_path = Path(output) / "report.pdf"
            output_path.write_bytes(b"report")
            progress(6, 12)
            return str(output_path)

        with tempfile.TemporaryDirectory() as output_folder:
            with patch("SharedLinkClient.gdown.download", side_effect=fake_download):
                result = download_shared_link(
                    "https://drive.google.com/file/d/example/view?usp=sharing",
                    output_folder,
                    progress_callback=lambda name, percent: progress.append(percent),
                )

            self.assertEqual(result["status"], "downloaded")
            self.assertEqual(Path(result["path"]).read_bytes(), b"report")
            self.assertEqual(progress, [50])

    def test_downloads_google_folder(self):
        def fake_download_folder(url, output, **kwargs):
            folder = Path(output) / "Shared Folder"
            folder.mkdir()
            (folder / "file.txt").write_text("contents", encoding="utf-8")
            return [str(folder / "file.txt")]

        with tempfile.TemporaryDirectory() as output_folder:
            with patch(
                "SharedLinkClient.gdown.download_folder",
                side_effect=fake_download_folder,
            ):
                result = download_shared_link(
                    "https://drive.google.com/drive/folders/example",
                    output_folder,
                )

            self.assertEqual(result["status"], "downloaded")
            self.assertEqual(
                Path(result["path"], "file.txt").read_text(encoding="utf-8"),
                "contents",
            )

    def test_lists_google_folder_without_downloading_files(self):
        def fake_list_folder(url, output, **kwargs):
            root = Path(output) / "Shared Folder"
            return [
                SimpleNamespace(
                    id="file-id",
                    path="subfolder/report.pdf",
                    local_path=str(root / "subfolder" / "report.pdf"),
                )
            ]

        with patch(
            "SharedLinkClient.gdown.download_folder",
            side_effect=fake_list_folder,
        ) as list_folder, patch("SharedLinkClient.gdown.download") as download:
            result = list_shared_link(
                "https://drive.google.com/drive/folders/folder-id"
            )

        self.assertEqual(result["name"], "Shared Folder")
        self.assertEqual(result["items"][0]["mimeType"], FOLDER_MIME)
        self.assertEqual(result["items"][0]["name"], "subfolder")
        self.assertTrue(list_folder.call_args.kwargs["skip_download"])
        download.assert_not_called()

    def test_lists_dropbox_shared_folder(self):
        dropbox_client = Mock()
        dropbox_client.list_shared_link_folder.return_value = [
            {"id": "/shared.txt", "name": "shared.txt", "mimeType": "application/octet-stream"}
        ]

        result = list_shared_link(
            "https://www.dropbox.com/scl/fo/folder-id?rlkey=abc",
            dropbox_client=dropbox_client,
        )

        self.assertEqual(result["provider"], "dropbox")
        self.assertEqual(result["items"][0]["name"], "shared.txt")
        dropbox_client.list_shared_link_folder.assert_called_once()

    def test_downloads_selected_google_file_not_the_whole_link(self):
        def fake_download(id, output, **kwargs):
            path = Path(output) / "report.pdf"
            path.write_bytes(b"report")
            return str(path)

        with tempfile.TemporaryDirectory() as output_folder:
            with patch("SharedLinkClient.gdown.download", side_effect=fake_download):
                result = download_shared_items(
                    "https://drive.google.com/file/d/file-id/view",
                    "google",
                    [
                        {
                            "id": "file-id",
                            "name": "report.pdf",
                            "mimeType": "application/octet-stream",
                            "shared_link_file": True,
                        }
                    ],
                    output_folder,
                )

            self.assertEqual(result["downloaded"], 1)
            self.assertEqual(
                Path(output_folder, "report.pdf").read_bytes(),
                b"report",
            )

    def test_dropbox_shared_download_uses_path_display(self):
        dropbox_client = Mock()
        dropbox_client.download_shared_link_file.return_value = {
            "status": "downloaded",
            "path": "/tmp/shared.txt",
            "name": "shared.txt",
        }

        with tempfile.TemporaryDirectory() as output_folder:
            stats = download_shared_items(
                "https://www.dropbox.com/scl/fo/folder-id?rlkey=abc",
                "dropbox",
                [
                    {
                        "id": "id:dropbox-file-id",
                        "path_display": "/shared.txt",
                        "name": "shared.txt",
                        "mimeType": "application/octet-stream",
                    }
                ],
                output_folder,
                dropbox_client=dropbox_client,
            )

        self.assertEqual(stats["downloaded"], 1)
        self.assertEqual(
            dropbox_client.download_shared_link_file.call_args.args[1],
            "/shared.txt",
        )

    def test_downloads_selected_google_folder_contents(self):
        def fake_download(id, output, **kwargs):
            path = Path(output) / "downloaded.tmp"
            path.write_bytes(id.encode())
            return str(path)

        with tempfile.TemporaryDirectory() as output_folder:
            with patch("SharedLinkClient.gdown.download", side_effect=fake_download):
                result = download_shared_items(
                    "https://drive.google.com/drive/folders/folder-id",
                    "google",
                    [
                        {
                            "id": "folder:reports",
                            "name": "reports",
                            "mimeType": FOLDER_MIME,
                            "relative_path": "reports",
                        }
                    ],
                    output_folder,
                    google_files=[
                        {
                            "id": "report-id",
                            "name": "report.pdf",
                            "mimeType": "application/octet-stream",
                            "relative_path": "reports/2025/report.pdf",
                        }
                    ],
                )

            self.assertEqual(result["downloaded"], 1)
            self.assertEqual(
                Path(output_folder, "reports", "2025", "report.pdf").read_bytes(),
                b"report-id",
            )

    def test_routes_dropbox_links_to_dropbox_downloader(self):
        expected = {"status": "downloaded", "path": "/tmp/file", "name": "file"}
        with patch(
            "SharedLinkClient.download_dropbox_shared_link",
            return_value=expected,
        ) as download:
            result = download_shared_link(
                "https://www.dropbox.com/s/example/file",
                "/tmp",
            )

        self.assertEqual(result, expected)
        download.assert_called_once()


if __name__ == "__main__":
    unittest.main()
