import sys
import json
import threading
from pathlib import Path
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

#Actual authentication code

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
_TOKEN_STORE_LOCK = threading.Lock()

def get_app_support_dir():
    base = Path.home() / "Library" / "Application Support" / "DriveToSSD"
    base.mkdir(parents=True, exist_ok=True)
    return base

def get_token_path():
    return get_app_support_dir() / "token.json"


def _read_token_store():
    token_path = get_token_path()
    if not token_path.exists():
        return {}
    try:
        token_data = json.loads(token_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Unable to read token file {token_path}: {exc}") from exc
    if not isinstance(token_data, dict):
        raise ValueError(f"Token file {token_path} must contain a JSON object.")

    if "google" not in token_data and "dropbox" not in token_data:
        return {"google": token_data} if token_data else {}
    return token_data


def load_provider_token(provider):
    with _TOKEN_STORE_LOCK:
        return _read_token_store().get(provider)


def save_provider_token(provider, token):
    with _TOKEN_STORE_LOCK:
        token_store = _read_token_store()
        token_store[provider] = token
        token_path = get_token_path()
        temporary_path = token_path.with_suffix(".json.tmp")
        temporary_path.write_text(json.dumps(token_store), encoding="utf-8")
        temporary_path.chmod(0o600)
        temporary_path.replace(token_path)


def remove_provider_token(provider):
    with _TOKEN_STORE_LOCK:
        token_store = _read_token_store()
        token_store.pop(provider, None)
        token_path = get_token_path()
        if token_store:
            temporary_path = token_path.with_suffix(".json.tmp")
            temporary_path.write_text(json.dumps(token_store), encoding="utf-8")
            temporary_path.chmod(0o600)
            temporary_path.replace(token_path)
        elif token_path.exists():
            token_path.unlink()


def get_credentials_path():
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    else:
        base = Path(__file__).resolve().parent
    return base / "credentials.json"

def get_credentials(force_reauth=False):
    creds = None
    credentials_path = get_credentials_path()

    token_info = None if force_reauth else load_provider_token("google")
    if token_info:
        try:
            creds = Credentials.from_authorized_user_info(token_info, SCOPES)
        except ValueError:
            creds = None

    if creds and creds.valid:
        return creds

    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        save_provider_token("google", json.loads(creds.to_json()))
        return creds

    flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), SCOPES)
    authorization_options = {"prompt": "select_account"} if force_reauth else {}
    creds = flow.run_local_server(
        host="localhost",
        port=0,
        open_browser=True,
        authorization_prompt_message="Open this URL in your browser: {url}",
        success_message="Authentication complete. You may close this tab.",
        **authorization_options,
    )

    save_provider_token("google", json.loads(creds.to_json()))
    return creds