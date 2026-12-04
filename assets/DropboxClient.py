import base64
import hashlib
import http.server
import json
import os
import secrets
import threading
import time
import urllib.parse
import webbrowser
from email.message import Message
from pathlib import Path

import requests

from Auth import (
    get_credentials_path,
    get_token_path,
    load_provider_token,
    save_provider_token,
)
from DriveClient import FOLDER_MIME, safe_filename, unique_path


DROPBOX_API = "https://api.dropboxapi.com/2"
DROPBOX_CONTENT = "https://content.dropboxapi.com/2"
DROPBOX_AUTH = "https://www.dropbox.com/oauth2/authorize"
DROPBOX_TOKEN = "https://api.dropboxapi.com/oauth2/token"
DROPBOX_REDIRECT_URI = "http://localhost:53682/callback"
DROPBOX_FOLDER_TAG = "folder"
DROPBOX_FILE_MIME = "application/octet-stream"
CHUNK_SIZE = 256 * 1024
MAX_RATE_LIMIT_RETRIES = 5
_DROPBOX_AUTH_LOCK = threading.Lock()


def get_dropbox_app_key():
    credentials_path = get_credentials_path()
    if not credentials_path.is_file():
        raise FileNotFoundError(f"OAuth credentials file not found: {credentials_path}")
    try:
        credentials = json.loads(credentials_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise RuntimeError(f"Unable to read credentials file: {exc}") from exc
    if not isinstance(credentials, dict):
        raise RuntimeError("Credentials file must contain a JSON object.")
    return str(credentials.get("dropbox_app_key", "")).strip()


class _OAuthCallbackHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        expected_state = self.server.oauth_state
        received_state = params.get("state", [""])[0]

        if parsed.path != "/callback" or received_state != expected_state:
            self.server.oauth_result = (None, "Dropbox authorization state did not match.")
            status = 400
            message = "Authorization failed. Return to the app and try again."
        elif "error" in params:
            self.server.oauth_result = (None, params["error"][0])
            status = 400
            message = "Dropbox authorization was denied. Return to the app."
        else:
            code = params.get("code", [""])[0]
            self.server.oauth_result = (code or None, None if code else "Dropbox returned no authorization code.")
            status = 200 if code else 400
            message = "Dropbox connected. You may close this tab and return to the app."

        body = message.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format_string, *args):
        return


class DropboxClient:
    def __init__(self, app_key, authorize=True, reauthorize=False):
        self.app_key = app_key.strip()
        if not self.app_key:
            raise ValueError("Enter your Dropbox app key before signing in.")
        self._lock = threading.Lock()
        self._token = self._load_token()
        if reauthorize:
            self._authorize(force_reapprove=True)
        elif self._token and self._token.get("refresh_token"):
            self._refresh_if_needed()
        elif not self._token and authorize:
            self._authorize()
        elif not self._token:
            raise RuntimeError("Dropbox is not connected. Sign in with Dropbox first.")

    def _load_token(self):
        token = load_provider_token("dropbox")
        if token is None:
            legacy_path = get_token_path().with_name("dropbox_token.json")
            if legacy_path.exists():
                try:
                    token = json.loads(legacy_path.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError) as exc:
                    raise RuntimeError(
                        f"Unable to read saved Dropbox authorization: {exc}"
                    ) from exc
                if not isinstance(token, dict):
                    raise RuntimeError(
                        "Saved Dropbox authorization is not a JSON object."
                    )
                if token.get("app_key") == self.app_key:
                    save_provider_token("dropbox", token)
                    legacy_path.unlink()
                else:
                    token = None
        if token is None:
            return None
        if not isinstance(token, dict):
            raise RuntimeError("Saved Dropbox authorization is not a JSON object.")
        if token.get("app_key") != self.app_key:
            return None
        return token

    def _save_token(self, token):
        token["app_key"] = self.app_key
        save_provider_token("dropbox", token)
        self._token = token

    def _authorize(self, force_reapprove=False):
        if not _DROPBOX_AUTH_LOCK.acquire(blocking=False):
            raise RuntimeError("Dropbox sign-in is already in progress.")
        try:
            self._run_authorization(force_reapprove)
        finally:
            _DROPBOX_AUTH_LOCK.release()

    def _run_authorization(self, force_reapprove=False):
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode("ascii")).digest()
        ).decode("ascii").rstrip("=")
        state = secrets.token_urlsafe(32)
        try:
            server = http.server.HTTPServer(
                ("127.0.0.1", 53682), _OAuthCallbackHandler
            )
        except OSError as exc:
            raise RuntimeError(
                "Dropbox could not open its sign-in callback on port 53682. "
                "Close any other Direct To Drive instance and try again."
            ) from exc
        server.timeout = 300
        server.oauth_state = state
        server.oauth_result = (None, "Timed out waiting for Dropbox authorization.")
        authorize_url = DROPBOX_AUTH + "?" + urllib.parse.urlencode(
            {
                "client_id": self.app_key,
                "response_type": "code",
                "redirect_uri": DROPBOX_REDIRECT_URI,
                "token_access_type": "offline",
                "force_reapprove": str(force_reapprove).lower(),
                "scope": (
                    "account_info.read files.metadata.read files.content.read "
                    "sharing.read"
                ),
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": state,
            }
        )

        try:
            if not webbrowser.open(authorize_url):
                raise RuntimeError(
                    "Could not open a browser for Dropbox authorization. "
                    "Check that a default browser is configured, then try again."
                )
            server.handle_request()
            code, error = server.oauth_result
        finally:
            server.server_close()

        if error:
            raise RuntimeError(error)

        response = requests.post(
            DROPBOX_TOKEN,
            data={
                "code": code,
                "grant_type": "authorization_code",
                "client_id": self.app_key,
                "redirect_uri": DROPBOX_REDIRECT_URI,
                "code_verifier": verifier,
            },
            timeout=30,
        )
        response.raise_for_status()
        self._save_token(self._token_from_response(response.json()))

    @staticmethod
    def _token_from_response(data):
        return {
            "access_token": data["access_token"],
            "refresh_token": data.get("refresh_token"),
            "expires_at": time.time() + int(data.get("expires_in", 14400)),
        }

    def _refresh_if_needed(self, force=False):
        if not self._token:
            return
        if not force and self._token.get("expires_at", 0) > time.time() + 60:
            return
        refresh_token = self._token.get("refresh_token")
        if not refresh_token:
            raise RuntimeError("The saved Dropbox authorization has expired. Sign in again.")
        response = requests.post(
            DROPBOX_TOKEN,
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": self.app_key,
            },
            timeout=30,
        )
        response.raise_for_status()
        refreshed = self._token_from_response(response.json())
        refreshed["refresh_token"] = refresh_token
        self._save_token(refreshed)

    def _request(self, url, **kwargs):
        headers = dict(kwargs.pop("headers", {}))
        for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
            with self._lock:
                self._refresh_if_needed()
                headers["Authorization"] = f"Bearer {self._token['access_token']}"
                response = requests.post(url, headers=headers, **kwargs)
                if response.status_code == 401 and self._token.get("refresh_token"):
                    response.close()
                    self._refresh_if_needed(force=True)
                    headers["Authorization"] = f"Bearer {self._token['access_token']}"
                    response = requests.post(url, headers=headers, **kwargs)
                if (
                    response.status_code != 429
                    or attempt == MAX_RATE_LIMIT_RETRIES
                ):
                    break
                retry_after = response.headers.get("Retry-After")
                response.close()
            try:
                delay = max(0.0, float(retry_after))
            except (TypeError, ValueError):
                delay = min(60.0, 2**attempt)
            time.sleep(delay)
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            if response.status_code == 401:
                try:
                    error_data = response.json()
                except ValueError:
                    error_data = {}
                error_summary = (
                    error_data.get("error_summary", "")
                    if isinstance(error_data, dict)
                    else ""
                )
                if "missing_scope" in error_summary:
                    raise RuntimeError(
                        "Dropbox denied this request because the app is missing a "
                        "required permission. Enable sharing.read and files.content.read "
                        "in the Dropbox app permissions, then reconnect Dropbox in this app."
                    ) from exc
                details = f": {error_summary}" if error_summary else ""
                raise RuntimeError(
                    "Dropbox rejected the authorization for this request. "
                    f"Reconnect Dropbox and try again{details}"
                ) from exc
            if response.status_code == 400:
                try:
                    error_data = response.json()
                except ValueError:
                    error_data = {}
                error_summary = (
                    error_data.get("error_summary", "")
                    if isinstance(error_data, dict)
                    else ""
                )
                if error_summary:
                    raise RuntimeError(
                        f"Dropbox rejected the shared-link request: {error_summary}"
                    ) from exc
            raise
        return response

    def _metadata_to_item(self, entry):
        is_folder = entry.get(".tag") == DROPBOX_FOLDER_TAG
        return {
            "id": entry.get("path_display") or entry.get("id"),
            "name": entry["name"],
            "mimeType": FOLDER_MIME if is_folder else DROPBOX_FILE_MIME,
            "size": entry.get("size"),
            "path_display": entry.get("path_display") or entry.get("id"),
        }

    def list_folder(self, path=""):
        response = self._request(
            f"{DROPBOX_API}/files/list_folder",
            json={"path": path, "recursive": False, "limit": 2000},
            timeout=60,
        )
        result = response.json()
        entries = result.get("entries", [])
        while result.get("has_more"):
            response = self._request(
                f"{DROPBOX_API}/files/list_folder/continue",
                json={"cursor": result["cursor"]},
                timeout=60,
            )
            result = response.json()
            entries.extend(result.get("entries", []))
        return [self._metadata_to_item(entry) for entry in entries]

    def list_shared_link_folder(self, link, path=""):
        response = self._request(
            f"{DROPBOX_API}/files/list_folder",
            json={
                "path": path,
                "recursive": False,
                "limit": 2000,
                "shared_link": {"url": link},
            },
            timeout=60,
        )
        result = response.json()
        entries = result.get("entries", [])
        while result.get("has_more"):
            response = self._request(
                f"{DROPBOX_API}/files/list_folder/continue",
                json={"cursor": result["cursor"]},
                timeout=60,
            )
            result = response.json()
            entries.extend(result.get("entries", []))
        items = []
        for entry in entries:
            item = self._metadata_to_item(entry)
            shared_path = entry.get("path_display")
            if not shared_path:
                shared_path = f"{path.rstrip('/')}/{entry['name']}"
            item["id"] = shared_path
            item["path_display"] = shared_path
            items.append(item)
        return items

    def search(self, query):
        response = self._request(
            f"{DROPBOX_API}/files/search_v2",
            json={"query": query, "options": {"max_results": 1000}},
            timeout=60,
        )
        result = response.json()
        matches = result.get("matches", [])
        while result.get("has_more"):
            response = self._request(
                f"{DROPBOX_API}/files/search/continue_v2",
                json={"cursor": result["cursor"]},
                timeout=60,
            )
            result = response.json()
            matches.extend(result.get("matches", []))
        return [
            self._metadata_to_item(match["metadata"])
            for match in matches
        ]

    def download_file(
        self,
        item_path,
        file_name,
        output_folder,
        progress_callback=None,
        conflict_mode="rename",
        cancel_check=None,
    ):
        os.makedirs(output_folder, exist_ok=True)
        clean_name = safe_filename(file_name)
        file_path = os.path.join(output_folder, clean_name)
        if os.path.exists(file_path):
            if conflict_mode == "skip":
                return {"status": "skipped", "path": file_path, "name": clean_name}
            if conflict_mode == "rename":
                file_path = unique_path(file_path)
            elif conflict_mode != "overwrite":
                raise ValueError(f"Unknown conflict_mode: {conflict_mode}")

        response = self._request(
            f"{DROPBOX_CONTENT}/files/download",
            headers={"Dropbox-API-Arg": json.dumps({"path": item_path})},
            stream=True,
            timeout=(30, 120),
        )
        total_size = int(response.headers.get("Content-Length", 0))
        temp_path = file_path + ".part"
        downloaded = 0
        try:
            with open(temp_path, "wb") as target:
                for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                    if cancel_check and cancel_check():
                        return {"status": "cancelled", "path": file_path, "name": clean_name}
                    if chunk:
                        target.write(chunk)
                        downloaded += len(chunk)
                        if progress_callback and total_size:
                            progress_callback(file_name, min(100, int(downloaded * 100 / total_size)))
            os.replace(temp_path, file_path)
        finally:
            response.close()
            if os.path.exists(temp_path):
                os.remove(temp_path)
        return {"status": "downloaded", "path": file_path, "name": clean_name}

    def download_shared_link_file(
        self,
        link,
        item_path,
        file_name,
        output_folder,
        progress_callback=None,
        conflict_mode="rename",
        cancel_check=None,
    ):
        os.makedirs(output_folder, exist_ok=True)
        clean_name = safe_filename(file_name)
        file_path = os.path.join(output_folder, clean_name)
        if os.path.exists(file_path):
            if conflict_mode == "skip":
                return {"status": "skipped", "path": file_path, "name": clean_name}
            if conflict_mode == "rename":
                file_path = unique_path(file_path)
            elif conflict_mode != "overwrite":
                raise ValueError(f"Unknown conflict_mode: {conflict_mode}")

        response = self._request(
            f"{DROPBOX_CONTENT}/sharing/get_shared_link_file",
            headers={
                "Dropbox-API-Arg": json.dumps({"url": link, "path": item_path})
            },
            stream=True,
            timeout=(30, 120),
        )
        total_size = int(response.headers.get("Content-Length", 0))
        temp_path = file_path + ".part"
        downloaded = 0
        try:
            with open(temp_path, "wb") as target:
                for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                    if cancel_check and cancel_check():
                        return {
                            "status": "cancelled",
                            "path": file_path,
                            "name": clean_name,
                        }
                    if chunk:
                        target.write(chunk)
                        downloaded += len(chunk)
                        if progress_callback and total_size:
                            progress_callback(
                                clean_name,
                                min(100, int(downloaded * 100 / total_size)),
                            )
            os.replace(temp_path, file_path)
        finally:
            response.close()
            if os.path.exists(temp_path):
                os.remove(temp_path)
        return {"status": "downloaded", "path": file_path, "name": clean_name}


def estimate_selection_size(client, items, cancel_check=None):
    total = 0
    for item in items:
        if cancel_check and cancel_check():
            return {"bytes": total, "unsized": 0, "cancelled": True}
        if item["mimeType"] == FOLDER_MIME:
            total += _folder_size_bytes(client, item["id"], cancel_check)
        elif item.get("size") is not None:
            total += int(item["size"])
    return {"bytes": total, "unsized": 0, "cancelled": False}


def _folder_size_bytes(client, path, cancel_check=None):
    total = 0
    for item in client.list_folder(path):
        if cancel_check and cancel_check():
            return total
        if item["mimeType"] == FOLDER_MIME:
            total += _folder_size_bytes(client, item["id"], cancel_check)
        elif item.get("size") is not None:
            total += int(item["size"])
    return total


def download_folder_recursive(
    client,
    folder_path,
    folder_name,
    output_folder,
    progress_callback=None,
    conflict_mode="rename",
    cancel_check=None,
):
    local_folder = os.path.join(output_folder, safe_filename(folder_name))
    os.makedirs(local_folder, exist_ok=True)
    stats = {"downloaded": 0, "skipped": 0, "failed": 0, "errors": []}

    for item in client.list_folder(folder_path):
        if cancel_check and cancel_check():
            break
        try:
            if item["mimeType"] == FOLDER_MIME:
                child = download_folder_recursive(
                    client,
                    item["id"],
                    item["name"],
                    local_folder,
                    progress_callback,
                    conflict_mode,
                    cancel_check,
                )
                for key in ("downloaded", "skipped", "failed"):
                    stats[key] += child[key]
                stats["errors"].extend(child["errors"])
            else:
                result = client.download_file(
                    item["id"],
                    item["name"],
                    local_folder,
                    progress_callback,
                    conflict_mode,
                    cancel_check,
                )
                if result["status"] == "downloaded":
                    stats["downloaded"] += 1
                elif result["status"] == "skipped":
                    stats["skipped"] += 1
        except Exception as exc:
            stats["failed"] += 1
            stats["errors"].append(f"{item['name']}: {exc}")
    return stats


def _shared_link_filename(response):
    disposition = response.headers.get("Content-Disposition", "")
    if disposition:
        message = Message()
        message["Content-Disposition"] = disposition
        filename = message.get_filename()
        if filename:
            return filename
    path_name = Path(urllib.parse.unquote(urllib.parse.urlparse(response.url).path)).name
    return path_name or "Dropbox download"


def download_shared_link(
    link,
    output_folder,
    progress_callback=None,
    conflict_mode="rename",
    cancel_check=None,
):
    parsed = urllib.parse.urlsplit(link.strip())
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (
        hostname == "dropbox.com"
        or hostname.endswith(".dropbox.com")
        or hostname == "dropboxusercontent.com"
        or hostname.endswith(".dropboxusercontent.com")
    ):
        raise ValueError("Enter an HTTPS Dropbox shared link.")

    query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    query["dl"] = "1"
    url = urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(query), parsed.fragment)
    )
    response = requests.get(url, stream=True, timeout=(30, 120))
    try:
        response.raise_for_status()
        if (
            "text/html" in response.headers.get("Content-Type", "").lower()
            and "attachment" not in response.headers.get("Content-Disposition", "").lower()
        ):
            raise RuntimeError("Dropbox returned a web page instead of a downloadable file.")
        file_name = safe_filename(_shared_link_filename(response))
        if not file_name or file_name in (".", ".."):
            file_name = "Dropbox download"
        os.makedirs(output_folder, exist_ok=True)
        file_path = os.path.join(output_folder, file_name)
        if os.path.exists(file_path):
            if conflict_mode == "skip":
                return {"status": "skipped", "path": file_path, "name": file_name}
            if conflict_mode == "rename":
                file_path = unique_path(file_path)
            elif conflict_mode != "overwrite":
                raise ValueError(f"Unknown conflict_mode: {conflict_mode}")

        temp_path = file_path + ".part"
        total_size = int(response.headers.get("Content-Length", 0))
        downloaded = 0
        try:
            with open(temp_path, "wb") as target:
                for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                    if cancel_check and cancel_check():
                        return {"status": "cancelled", "path": file_path, "name": file_name}
                    if chunk:
                        target.write(chunk)
                        downloaded += len(chunk)
                        if progress_callback and total_size:
                            progress_callback(
                                file_name,
                                min(100, int(downloaded * 100 / total_size)),
                            )
            os.replace(temp_path, file_path)
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        return {"status": "downloaded", "path": file_path, "name": file_name}
    finally:
        response.close()
