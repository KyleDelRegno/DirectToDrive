import os
import re
import tempfile
import urllib.parse
from pathlib import Path

import gdown

from DriveClient import FOLDER_MIME, safe_filename, unique_path
from assets.DropboxClient import download_shared_link as download_dropbox_shared_link


GOOGLE_FILE_MIME = "application/octet-stream"
GOOGLE_DRIVE_HOSTS = {
    "drive.google.com",
    "docs.google.com",
    "drive.usercontent.google.com",
}
DROPBOX_HOSTS = {"dropbox.com", "dropboxusercontent.com"}


def download_shared_items(
    link,
    provider,
    items,
    output_folder,
    dropbox_client=None,
    google_files=None,
    progress_callback=None,
    conflict_mode="rename",
    cancel_check=None,
):
    stats = {"downloaded": 0, "skipped": 0, "failed": 0, "errors": []}
    os.makedirs(output_folder, exist_ok=True)

    if provider == "google":
        files_by_id = {item["id"]: item for item in google_files or []}
        selected_files = []
        for item in items:
            if item["mimeType"] == FOLDER_MIME:
                prefix = item["relative_path"].rstrip("/") + "/"
                selected_files.extend(
                    (
                        file,
                        Path(file["relative_path"]).relative_to(item["relative_path"]),
                        item["name"],
                    )
                    for file in (google_files or [])
                    if file["relative_path"].startswith(prefix)
                )
            elif item.get("shared_link_file"):
                selected_files.append((item, Path(item["name"]), None))
            else:
                selected_files.append((files_by_id[item["id"]], Path(item["name"]), None))
        deduplicated = {}
        for selected in selected_files:
            file, _, folder_name = selected
            previous = deduplicated.get(file["id"])
            if previous is None or folder_name:
                deduplicated[file["id"]] = selected
        selected_files = list(deduplicated.values())

        for item, relative_path, selected_folder_name in selected_files:
            if cancel_check and cancel_check():
                break
            try:
                target_folder = Path(output_folder)
                if selected_folder_name:
                    target_folder /= safe_filename(selected_folder_name)
                    if str(relative_path.parent) != ".":
                        target_folder /= relative_path.parent
                target_folder.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(
                    prefix=".shared-download-", dir=output_folder
                ) as stage:
                    def report(bytes_downloaded, total_bytes):
                        if cancel_check and cancel_check():
                            raise DownloadCancelled()
                        if progress_callback and total_bytes:
                            progress_callback(
                                item["name"],
                                min(100, int(bytes_downloaded * 100 / total_bytes)),
                            )

                    try:
                        downloaded_path = gdown.download(
                            id=item["id"],
                            output=stage + os.sep,
                            quiet=True,
                            use_cookies=False,
                            progress=report,
                        )
                        if not downloaded_path:
                            raise RuntimeError("Google Drive did not return a file.")
                        source_path = Path(downloaded_path)
                        destination = _destination_path(
                            target_folder
                            / safe_filename(
                                source_path.name
                                if item.get("shared_link_file")
                                else relative_path.name
                            ),
                            target_folder,
                            conflict_mode,
                        )
                        if destination is None:
                            stats["skipped"] += 1
                        else:
                            os.replace(source_path, destination)
                            stats["downloaded"] += 1
                    except DownloadCancelled:
                        break
            except Exception as exc:
                stats["failed"] += 1
                stats["errors"].append(f"{item['name']}: {exc}")
        return stats

    if not dropbox_client:
        raise RuntimeError("Sign in to Dropbox before downloading shared-link items.")
    for item in items:
        if cancel_check and cancel_check():
            break
        try:
            if item["mimeType"] == FOLDER_MIME:
                folder = Path(output_folder) / safe_filename(item["name"])
                folder.mkdir(parents=True, exist_ok=True)
                children = dropbox_client.list_shared_link_folder(link, item["id"])
                child_stats = download_shared_items(
                    link,
                    provider,
                    children,
                    str(folder),
                    dropbox_client=dropbox_client,
                    progress_callback=progress_callback,
                    conflict_mode=conflict_mode,
                    cancel_check=cancel_check,
                )
                for key in ("downloaded", "skipped", "failed"):
                    stats[key] += child_stats[key]
                stats["errors"].extend(child_stats["errors"])
            elif item.get("shared_link_file"):
                result = download_dropbox_shared_link(
                    link,
                    output_folder,
                    progress_callback=progress_callback,
                    conflict_mode=conflict_mode,
                    cancel_check=cancel_check,
                )
                if result["status"] in stats:
                    stats[result["status"]] += 1
            else:
                result = dropbox_client.download_shared_link_file(
                    link,
                    item.get("path_display") or item["id"],
                    item["name"],
                    output_folder,
                    progress_callback=progress_callback,
                    conflict_mode=conflict_mode,
                    cancel_check=cancel_check,
                )
                if result["status"] in stats:
                    stats[result["status"]] += 1
        except Exception as exc:
            stats["failed"] += 1
            stats["errors"].append(f"{item['name']}: {exc}")
    return stats


class DownloadCancelled(Exception):
    pass


def _host_matches(hostname, domains):
    return any(hostname == domain or hostname.endswith(f".{domain}") for domain in domains)


def get_shared_link_provider(link):
    parsed = urllib.parse.urlsplit(link.strip())
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme != "https":
        raise ValueError("Paste an HTTPS Google Drive or Dropbox shared link.")
    if _host_matches(hostname, GOOGLE_DRIVE_HOSTS):
        return "google"
    if _host_matches(hostname, DROPBOX_HOSTS):
        return "dropbox"
    raise ValueError("The link must be from Google Drive or Dropbox.")


def _google_file_id(parsed):
    query = urllib.parse.parse_qs(parsed.query)
    if query.get("id"):
        return query["id"][0]
    match = re.search(r"/d/([^/]+)", parsed.path)
    return match.group(1) if match else None


def _google_folder_contents(link):
    with tempfile.TemporaryDirectory(prefix=".shared-link-list-") as stage:
        files = gdown.download_folder(
            url=link,
            output=stage + os.sep,
            quiet=True,
            use_cookies=False,
            skip_download=True,
        )
        if files is None:
            raise RuntimeError("Google Drive did not return any shareable folder items.")
        if not files:
            return "Google Drive folder", [], []

        root_name = Path(files[0].local_path).relative_to(stage).parts[0]
        flattened = []
        folder_paths = set()
        for file in files:
            relative_path = Path(file.path).as_posix()
            parts = Path(relative_path).parts
            for index in range(1, len(parts)):
                folder_paths.add(Path(*parts[:index]).as_posix())
            flattened.append(
                {
                    "id": file.id,
                    "name": Path(relative_path).name,
                    "mimeType": GOOGLE_FILE_MIME,
                    "relative_path": relative_path,
                }
            )
        folders = [
            {
                "id": f"folder:{folder_path}",
                "name": Path(folder_path).name,
                "mimeType": FOLDER_MIME,
                "relative_path": folder_path,
            }
            for folder_path in sorted(folder_paths)
        ]
        return root_name, flattened, folders


def list_shared_link(link, dropbox_client=None, path=""):
    provider = get_shared_link_provider(link)
    parsed = urllib.parse.urlsplit(link.strip())
    if provider == "google":
        if "/folders/" in parsed.path:
            root_name, files, folders = _google_folder_contents(link)
            parent = path.strip("/")
            entries = []
            for folder in folders:
                folder_path = folder["relative_path"]
                if Path(folder_path).parent.as_posix() != (parent or "."):
                    continue
                entries.append(folder)
            for item in files:
                item_parent = Path(item["relative_path"]).parent.as_posix()
                if item_parent == (parent or "."):
                    entries.append(item)
            return {
                "provider": provider,
                "name": root_name,
                "items": entries,
                "files": files,
                "path": parent,
            }

        file_id = _google_file_id(parsed)
        if not file_id:
            raise ValueError("Could not identify a file in this Google Drive link.")
        return {
            "provider": provider,
            "name": "Google Drive file",
            "items": [
                {
                    "id": file_id,
                    "name": "Google Drive file",
                    "mimeType": GOOGLE_FILE_MIME,
                    "shared_link_file": True,
                }
            ],
            "files": [],
            "path": "",
        }

    is_folder_link = "/scl/fo/" in parsed.path or "/sh/" in parsed.path
    if is_folder_link:
        if not dropbox_client:
            raise RuntimeError(
                "Sign in to Dropbox from the Dropbox Drive screen before browsing a shared folder."
            )
        items = dropbox_client.list_shared_link_folder(link, path)
        return {
            "provider": provider,
            "name": Path(parsed.path.rstrip("/")).name or "Dropbox shared folder",
            "items": items,
            "files": [],
            "path": path,
        }

    name = Path(urllib.parse.unquote(parsed.path.rstrip("/"))).name
    if not name or name in (".", ".."):
        name = "Dropbox shared file"
    return {
        "provider": provider,
        "name": name,
        "items": [
            {
                "id": link,
                "name": name,
                "mimeType": GOOGLE_FILE_MIME,
                "shared_link_file": True,
            }
        ],
        "files": [],
        "path": "",
    }


def _destination_path(source_path, output_folder, conflict_mode):
    destination = Path(output_folder) / safe_filename(source_path.name)
    if destination.exists():
        if conflict_mode == "skip":
            return None
        if conflict_mode == "rename":
            return Path(unique_path(str(destination)))
        if conflict_mode == "overwrite":
            if destination.is_dir():
                raise ValueError("Overwriting an existing downloaded folder is not supported.")
        else:
            raise ValueError(f"Unknown conflict_mode: {conflict_mode}")
    return destination


def _download_google_shared_link(
    link,
    output_folder,
    progress_callback=None,
    conflict_mode="rename",
    cancel_check=None,
):
    parsed = urllib.parse.urlsplit(link.strip())
    is_folder = "/folders/" in parsed.path
    os.makedirs(output_folder, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix=".shared-download-", dir=output_folder) as stage:
        if is_folder:
            if cancel_check and cancel_check():
                return {"status": "cancelled", "path": "", "name": ""}
            results = gdown.download_folder(
                url=link,
                output=stage + os.sep,
                quiet=True,
                use_cookies=False,
            )
            if results is None:
                raise RuntimeError("Google Drive did not return downloadable folder contents.")
            staged_items = list(Path(stage).iterdir())
            if not staged_items:
                raise RuntimeError("Google Drive returned an empty download result.")
        else:
            def report(bytes_downloaded, total_bytes):
                if cancel_check and cancel_check():
                    raise DownloadCancelled()
                if progress_callback and total_bytes:
                    percent = min(100, int(bytes_downloaded * 100 / total_bytes))
                    progress_callback("Google Drive link", percent)

            try:
                result = gdown.download(
                    url=link,
                    output=stage + os.sep,
                    quiet=True,
                    use_cookies=False,
                    fuzzy=True,
                    progress=report,
                )
            except DownloadCancelled:
                return {"status": "cancelled", "path": "", "name": ""}
            if not result:
                raise RuntimeError("Google Drive did not return a downloadable file.")
            staged_items = [Path(result)]

        downloaded = []
        skipped = []
        for source_path in staged_items:
            destination = _destination_path(source_path, output_folder, conflict_mode)
            if destination is None:
                skipped.append(source_path.name)
                continue
            os.replace(source_path, destination)
            downloaded.append(destination)

        if not downloaded and skipped:
            return {
                "status": "skipped",
                "path": str(Path(output_folder) / safe_filename(staged_items[0].name)),
                "name": staged_items[0].name,
            }
        name = downloaded[0].name if len(downloaded) == 1 else f"{len(downloaded)} Google Drive items"
        return {
            "status": "downloaded",
            "path": str(downloaded[0].parent if len(downloaded) > 1 else downloaded[0]),
            "name": name,
        }


def download_shared_link(
    link,
    output_folder,
    progress_callback=None,
    conflict_mode="rename",
    cancel_check=None,
):
    provider = get_shared_link_provider(link)
    if provider == "google":
        return _download_google_shared_link(
            link,
            output_folder,
            progress_callback=progress_callback,
            conflict_mode=conflict_mode,
            cancel_check=cancel_check,
        )
    return download_dropbox_shared_link(
        link,
        output_folder,
        progress_callback=progress_callback,
        conflict_mode=conflict_mode,
        cancel_check=cancel_check,
    )
