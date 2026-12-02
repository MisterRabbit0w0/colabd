#!/usr/bin/env python3
"""Secure identity-based multi-account store and scope inspector for colabd.

Accounts are uniquely identified by normalized (email, auth_mode):
  - oauth2 -> <email>          (stored in dir: oauth2__<safe_email>)
  - adc    -> adc:<email>      (stored in dir: adc__<safe_email>)

Manages OS keyring slots, 0600 ADC snapshots, per-account sessions.json,
OAuth2 token revocation, scope validation, and optional orphan unassignment.
"""

import argparse
import contextlib
import datetime
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from typing import Any, Callable, Dict, List, Optional, Tuple

COLAB_KEYRING_SERVICE = "google-colab-cli"
COLAB_KEYRING_USER = "oauth_token"
PROFILE_KEYRING_SERVICE = "colabd-accounts"
PROFILE_KEYRING_USER_PREFIX = "oauth_token:"
KEYRING_TIMEOUT_SECONDS = 15.0

REVOKE_URL = "https://oauth2.googleapis.com/revoke"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
DEFAULT_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
DEFAULT_DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
REMOTE_REDIRECT_URI = "https://sdk.cloud.google.com/applicationdefaultauthcode.html"
DEFAULT_CLOUD_SDK_ADC_CLIENT_ID = (
    "764086051850-6qr4p6gpi6hn506pt8ejuq83di341hur.apps.googleusercontent.com"
)

QUOTA_PROJECT_ERR_MARKERS = (
    "quota project",
    "has not been used in project",
    "accessnotconfigured",
    "service_disabled",
    "x-goog-user-project",
)

SCOPE_OPENID = "openid"
SCOPE_PROFILE = "https://www.googleapis.com/auth/userinfo.profile"
SCOPE_EMAIL = "https://www.googleapis.com/auth/userinfo.email"
SCOPE_CLOUD = "https://www.googleapis.com/auth/cloud-platform"
SCOPE_COLAB = "https://www.googleapis.com/auth/colaboratory"
SCOPE_DRIVE_FILE = "https://www.googleapis.com/auth/drive.file"
SCOPE_DRIVE_FULL = "https://www.googleapis.com/auth/drive"
SCOPE_DRIVE = SCOPE_DRIVE_FILE  # backward-compatible alias

# Exact 6 scopes that google-colab-cli v0.8.0 refreshes unconditionally on every
# token refresh and `colab whoami`. Missing ANY of them causes HTTP 400 invalid_scope.
OAUTH2_PUBLIC_SCOPES = [
    SCOPE_OPENID,
    SCOPE_PROFILE,
    SCOPE_EMAIL,
    SCOPE_CLOUD,
    SCOPE_COLAB,
    SCOPE_DRIVE_FILE,
]
# Single-login full scope set: all 6 colab-cli scopes + full Drive scope for
# verification-free remote VM Drive API streaming & rclone mounting.
OAUTH2_FULL_SCOPES = OAUTH2_PUBLIC_SCOPES + [SCOPE_DRIVE_FULL]

REQUIRED_SCOPES = {
    "oauth2": list(OAUTH2_PUBLIC_SCOPES),
    "adc": [SCOPE_COLAB, SCOPE_CLOUD],
}
OPTIONAL_SCOPES = {
    "oauth2": [],
    "adc": [SCOPE_EMAIL],
}

FIELD_SEP = "\x1f"


def _ensure_private_dir(path: pathlib.Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _atomic_write_private(path: pathlib.Path, content: str) -> None:
    _ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.tmp.", dir=str(path.parent))
    try:
        try:
            os.chmod(tmp_name, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_json_dict(path: pathlib.Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _remove_file_quiet(path: pathlib.Path) -> None:
    try:
        if path.exists() or path.is_symlink():
            path.unlink()
    except OSError:
        pass


def _normalize_email(email: str) -> str:
    cleaned = email.strip().lower()
    if not cleaned or "@" not in cleaned or any(ch.isspace() for ch in cleaned):
        raise ValueError(f"Invalid account email identity: {email!r}")
    return cleaned


def _canonical_id(email: str, auth_mode: str) -> str:
    norm = _normalize_email(email)
    return f"adc:{norm}" if auth_mode == "adc" else norm


def _dir_key_for(email: str, auth_mode: str) -> str:
    norm = _normalize_email(email)
    safe = re.sub(r"[^a-z0-9@._+-]", "_", norm)
    return f"{'adc' if auth_mode == 'adc' else 'oauth2'}__{safe}"


def _legacy_token_path(colab_config_dir: str) -> pathlib.Path:
    return pathlib.Path(os.path.expanduser(colab_config_dir)) / "token.json"


def _run_with_timeout(func, *args, timeout: float = KEYRING_TIMEOUT_SECONDS):
    result = None
    error: Optional[BaseException] = None

    def worker() -> None:
        nonlocal result, error
        try:
            result = func(*args)
        except BaseException as exc:  # pragma: no cover
            error = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    if thread.is_alive():
        raise TimeoutError(f"Keyring operation timed out after {timeout:.1f}s")
    if error is not None:
        raise error
    return result


class _KeyringAdapter:
    """Abstraction over OS keyring or an isolated file keyring for tests."""

    def __init__(self) -> None:
        env_file = os.environ.get("COLABD_KEYRING_FILE", "").strip()
        self.file_path = pathlib.Path(env_file) if env_file else None
        self._keyring = None
        if self.file_path is None:
            try:
                import keyring  # type: ignore

                self._keyring = keyring
            except Exception:
                self._keyring = None

    def _load_file_db(self) -> Dict[str, Dict[str, str]]:
        assert self.file_path is not None
        return _read_json_dict(self.file_path)

    def _save_file_db(self, db: Dict[str, Dict[str, str]]) -> None:
        assert self.file_path is not None
        _atomic_write_private(self.file_path, json.dumps(db, indent=2, sort_keys=True))

    def get(self, service: str, username: str) -> Tuple[Optional[str], bool]:
        if self.file_path is not None:
            return self._load_file_db().get(service, {}).get(username), True
        if self._keyring is None:
            return None, False
        try:
            return _run_with_timeout(self._keyring.get_password, service, username), True
        except Exception:
            return None, False

    def set(self, service: str, username: str, secret: str) -> bool:
        if self.file_path is not None:
            db = self._load_file_db()
            db.setdefault(service, {})[username] = secret
            self._save_file_db(db)
            return True
        if self._keyring is None:
            return False
        try:
            _run_with_timeout(self._keyring.set_password, service, username, secret)
            return True
        except Exception:
            return False

    def delete(self, service: str, username: str) -> bool:
        if self.file_path is not None:
            db = self._load_file_db()
            svc = db.get(service)
            if isinstance(svc, dict) and username in svc:
                del svc[username]
                if not svc:
                    del db[service]
                self._save_file_db(db)
            return True

        if self._keyring is not None:
            try:
                _run_with_timeout(self._keyring.delete_password, service, username)
                return True
            except Exception as exc:
                if type(exc).__name__ == "PasswordDeleteError":
                    return True

        cli_cmds = []
        if sys.platform == "darwin" and shutil.which("security"):
            cli_cmds.append((["security", "delete-generic-password", "-s", service, "-a", username], (0, 44)))
        elif sys.platform.startswith("linux") and shutil.which("secret-tool"):
            cli_cmds.append((["secret-tool", "clear", "service", service, "username", username], (0,)))

        for cmd, ok_codes in cli_cmds:
            try:
                res = subprocess.run(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=KEYRING_TIMEOUT_SECONDS,
                    check=False,
                )
                return res.returncode in ok_codes
            except Exception:
                return False
        return False


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_meta(pdir: pathlib.Path) -> Dict[str, Any]:
    return _read_json_dict(pdir / "meta.json")


def _save_meta(pdir: pathlib.Path, meta: Dict[str, Any]) -> None:
    _ensure_private_dir(pdir)
    meta["updated_at"] = _now_iso()
    _atomic_write_private(pdir / "meta.json", json.dumps(meta, indent=2, ensure_ascii=False) + "\n")


def _iter_accounts(accounts_dir: str) -> List[Tuple[pathlib.Path, Dict[str, Any]]]:
    base = pathlib.Path(accounts_dir)
    if not base.is_dir():
        return []
    items: List[Tuple[pathlib.Path, Dict[str, Any]]] = []
    for entry in sorted(base.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() or not (entry / "meta.json").is_file():
            continue
        meta = _load_meta(entry)
        mode = str(meta.get("auth_mode") or "oauth2")
        email = str(meta.get("email") or "").strip().lower()
        if not meta.get("id"):
            meta["id"] = _canonical_id(email, mode) if (email and "@" in email) else str(meta.get("name") or entry.name)
        meta.setdefault("dir_key", entry.name)
        meta.setdefault("auth_mode", mode)
        meta.setdefault("email", email)
        meta.setdefault("note", "")
        items.append((entry, meta))
    items.sort(key=lambda pair: str(pair[1].get("id", "")).lower())
    return items


def _resolve_account(accounts_dir: str, query: str) -> Optional[Tuple[pathlib.Path, Dict[str, Any]]]:
    q = query.strip()
    if not q:
        return None
    q_low = q.lower()
    entries = _iter_accounts(accounts_dir)

    for pdir, meta in entries:
        if str(meta.get("id", "")).lower() == q_low:
            return pdir, meta
    for pdir, meta in entries:
        if pdir.name.lower() == q_low or str(meta.get("name", "")).lower() == q_low:
            return pdir, meta
    email_matches = [pair for pair in entries if str(pair[1].get("email", "")).lower() == q_low]
    return email_matches[0] if len(email_matches) == 1 else None


def _parse_sessions_file(path: pathlib.Path) -> List[Tuple[str, str, str, str]]:
    data = _read_json_dict(path)
    rows: List[Tuple[str, str, str, str]] = []
    for name, item in sorted(data.items()):
        if not isinstance(item, dict):
            continue
        rows.append(
            (
                str(name),
                str(item.get("accelerator") or "NONE"),
                str(item.get("machine_shape") or "STANDARD"),
                str(item.get("endpoint") or ""),
            )
        )
    return rows


def _sanitize_tsv(value: str) -> str:
    return value.replace(FIELD_SEP, " ").replace("\t", " ").replace("\r", " ").replace("\n", " ").strip()


def _format_identity_row(info: Dict[str, Any]) -> str:
    return FIELD_SEP.join(
        [
            _sanitize_tsv(info["email"]),
            "1" if info["scope_checked"] else "0",
            _sanitize_tsv(",".join(info["missing_req"])),
            _sanitize_tsv(",".join(info["missing_opt"])),
            _sanitize_tsv(",".join(info["scopes"])),
        ]
    )


def _read_active_oauth_token(kr: _KeyringAdapter, colab_config_dir: str) -> Tuple[Optional[str], str]:
    token, _ = kr.get(COLAB_KEYRING_SERVICE, COLAB_KEYRING_USER)
    if token:
        return token, "keyring"
    legacy = _legacy_token_path(colab_config_dir)
    if legacy.exists():
        try:
            content = legacy.read_text(encoding="utf-8").strip()
            if content:
                return content, "legacy"
        except OSError:
            pass
    return None, "none"


def _write_active_oauth_token(kr: _KeyringAdapter, colab_config_dir: str, token_json: str) -> str:
    legacy = _legacy_token_path(colab_config_dir)
    if kr.set(COLAB_KEYRING_SERVICE, COLAB_KEYRING_USER, token_json):
        _remove_file_quiet(legacy)
        return "keyring"
    _atomic_write_private(legacy, token_json)
    return "legacy"


def _read_profile_oauth_token(
    kr: _KeyringAdapter, pdir: pathlib.Path, dir_key: str, acc_id: str
) -> Optional[str]:
    tok, _ = kr.get(PROFILE_KEYRING_SERVICE, PROFILE_KEYRING_USER_PREFIX + dir_key)
    if not tok and dir_key != acc_id:
        tok, _ = kr.get(PROFILE_KEYRING_SERVICE, PROFILE_KEYRING_USER_PREFIX + acc_id)
    fallback_file = pdir / "oauth_token.json"
    if not tok and fallback_file.is_file():
        try:
            tok = fallback_file.read_text(encoding="utf-8").strip()
        except OSError:
            tok = None
    return tok or None


def _delete_profile_keyring_entries(kr: _KeyringAdapter, dir_key: str, acc_id: str) -> None:
    kr.delete(PROFILE_KEYRING_SERVICE, PROFILE_KEYRING_USER_PREFIX + dir_key)
    if dir_key != acc_id:
        kr.delete(PROFILE_KEYRING_SERVICE, PROFILE_KEYRING_USER_PREFIX + acc_id)


def _short_scope_name(scope: str) -> str:
    return scope.rsplit("/", 1)[-1] if "/" in scope else scope


def _extract_adc_email(adc_path: Optional[str]) -> str:
    if not adc_path:
        return ""
    data = _read_json_dict(pathlib.Path(os.path.expanduser(adc_path)))
    for key in ("client_email", "mock_email", "email"):
        val = str(data.get(key) or "").strip().lower()
        if val and "@" in val:
            return val
    return ""


def _evaluate_scopes(
    scopes: List[str],
    auth_mode: str,
    email: str = "",
    expect_full_drive: bool = False,
) -> Tuple[List[str], List[str]]:
    scope_set = set(scopes)
    # Google tokeninfo may emit OIDC short scopes 'email' / 'profile' instead of full URIs.
    if "email" in scope_set:
        scope_set.add(SCOPE_EMAIL)
    if "profile" in scope_set:
        scope_set.add(SCOPE_PROFILE)

    missing_req = [req for req in REQUIRED_SCOPES.get(auth_mode, []) if req not in scope_set]
    missing_opt = [opt for opt in OPTIONAL_SCOPES.get(auth_mode, []) if opt not in scope_set]
    if expect_full_drive and SCOPE_DRIVE_FULL not in scope_set and SCOPE_DRIVE_FULL not in missing_opt:
        missing_opt.append(SCOPE_DRIVE_FULL)
    if auth_mode == "adc" and not email and SCOPE_EMAIL not in scope_set and SCOPE_EMAIL not in missing_req:
        missing_req.append(SCOPE_EMAIL)
    return missing_req, missing_opt


def _parse_whoami_output(
    text: str,
    auth_mode: str,
    adc_file: str = "",
    extra_scopes: Optional[List[str]] = None,
    expect_full_drive: bool = False,
) -> Dict[str, Any]:
    email = ""
    scopes: List[str] = []
    saw_scopes_header = False

    for line in text.splitlines():
        m_email = re.match(r"^\s*Email:\s*(\S+@\S+)\s*$", line)
        if m_email:
            email = m_email.group(1).strip().lower()
            continue
        if re.match(r"^\s*Scopes:\s*(?:<none>)?\s*$", line):
            saw_scopes_header = True
            continue
        if saw_scopes_header:
            m_sc = re.match(r"^\s*-\s+(\S+)\s*$", line)
            if m_sc:
                scopes.append(m_sc.group(1).strip())

    for sc in extra_scopes or ():
        s = sc.strip()
        if s:
            scopes.append(s)

    if not email and auth_mode == "adc" and adc_file:
        email = _extract_adc_email(adc_file)

    missing_req, missing_opt = (
        _evaluate_scopes(scopes, auth_mode, email=email, expect_full_drive=expect_full_drive)
        if saw_scopes_header
        else ([], [])
    )
    return {
        "email": email,
        "scope_checked": saw_scopes_header,
        "scopes": sorted(set(scopes)),
        "missing_req": missing_req,
        "missing_opt": missing_opt,
    }


def _extract_oauth_client_id(cfg: Optional[Dict[str, Any]]) -> str:
    if not isinstance(cfg, dict):
        return ""
    inner = cfg.get("installed") or cfg.get("web") or cfg
    return str(inner.get("client_id") or "").strip() if isinstance(inner, dict) else ""


def _is_default_cloud_sdk_client(cfg: Optional[Dict[str, Any]]) -> bool:
    return _extract_oauth_client_id(cfg) == DEFAULT_CLOUD_SDK_ADC_CLIENT_ID


def load_colab_oauth_client_config_with_meta(
    config_path: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], str, Optional[str]]:
    """Resolve OAuth2 client config with `(config_dict, client_kind, custom_file_path)`.

    `client_kind` is `"custom"` (user-supplied Desktop OAuth client whose `client_id`
    differs from Google's default Cloud SDK `764086051850-...`), `"default"`, or `"missing"`.
    """
    candidates: List[pathlib.Path] = []
    for raw in (
        config_path,
        os.environ.get("COLABD_OAUTH_CLIENT_CONFIG", "").strip(),
        "~/.colab-cli-oauth-config.json",
    ):
        if raw:
            candidates.append(pathlib.Path(os.path.expanduser(raw)))

    for cand in candidates:
        data = _read_json_dict(cand)
        if data:
            if _is_default_cloud_sdk_client(data):
                return data, "default", None
            return data, "custom", str(cand)

    try:
        from importlib import resources

        ref = resources.files("colab_cli").joinpath("oauth_config.json")
        if ref.is_file():
            data = json.loads(ref.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data, ("default" if _is_default_cloud_sdk_client(data) else "custom"), None
    except Exception:
        pass
    return None, "missing", None


def load_colab_oauth_client_config(config_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Resolve OAuth2 installed-app client config using google-colab-cli's exact lookup order."""
    cfg, _kind, _path = load_colab_oauth_client_config_with_meta(config_path=config_path)
    return cfg


def resolve_oauth2_login_scopes(cfg: Optional[Dict[str, Any]]) -> List[str]:
    """Select safe OAuth2 login scopes based on the active OAuth client configuration.

    Google blocks the default Cloud SDK client (`764086051850-...`) from requesting the
    restricted full Google Drive scope (`https://www.googleapis.com/auth/drive`), showing
    "This app is blocked" ("此应用已被阻止"). Default clients therefore request the 6 verified
    `OAUTH2_PUBLIC_SCOPES`, while custom Desktop OAuth clients request all 7 `OAUTH2_FULL_SCOPES`.
    Override explicitly via `COLABD_OAUTH_REQUEST_FULL_DRIVE=1|0`.
    """
    override = os.environ.get("COLABD_OAUTH_REQUEST_FULL_DRIVE", "").strip().lower()
    if override in ("1", "true", "yes"):
        return list(OAUTH2_FULL_SCOPES)
    if override in ("0", "false", "no") or cfg is None or _is_default_cloud_sdk_client(cfg):
        return list(OAUTH2_PUBLIC_SCOPES)
    return list(OAUTH2_FULL_SCOPES)


def build_minimal_authorized_user_dict(
    raw_info: Dict[str, Any],
    fallback_client_config: Optional[Dict[str, Any]] = None,
    quota_project_id: Optional[str] = None,
) -> Optional[Dict[str, str]]:
    """Build a stripped minimal `authorized_user` ADC dict (preserving `quota_project_id`)."""
    if not isinstance(raw_info, dict):
        return None
    cred_type = str(raw_info.get("type") or "").strip()
    if cred_type and cred_type != "authorized_user":
        return None

    fallback_installed: Dict[str, Any] = {}
    if isinstance(fallback_client_config, dict):
        inner = fallback_client_config.get("installed") or fallback_client_config.get("web") or {}
        if isinstance(inner, dict):
            fallback_installed = inner

    client_id = str(raw_info.get("client_id") or fallback_installed.get("client_id") or "").strip()
    client_secret = str(raw_info.get("client_secret") or fallback_installed.get("client_secret") or "").strip()
    refresh_token = str(raw_info.get("refresh_token") or "").strip()
    if not (client_id and client_secret and refresh_token):
        return None

    token_uri = str(
        os.environ.get("COLABD_TOKEN_URI", "").strip()
        or raw_info.get("token_uri")
        or fallback_installed.get("token_uri")
        or DEFAULT_TOKEN_URI
    ).strip()

    out: Dict[str, str] = {
        "type": "authorized_user",
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "token_uri": token_uri,
    }
    resolved_qp = str(
        (quota_project_id if quota_project_id is not None else "")
        or os.environ.get("COLABD_DRIVE_QUOTA_PROJECT", "").strip()
        or os.environ.get("GOOGLE_CLOUD_QUOTA_PROJECT", "").strip()
        or raw_info.get("quota_project_id")
        or ""
    ).strip()
    if resolved_qp:
        out["quota_project_id"] = resolved_qp
    return out


def refresh_access_token_from_minimal_adc(
    minimal_adc: Dict[str, str],
    scopes: Optional[List[str]] = None,
    timeout: float = 15.0,
) -> Tuple[str, List[str], Optional[int]]:
    """Exchange a refresh_token directly against the OAuth2 token endpoint."""
    form: Dict[str, str] = {
        "grant_type": "refresh_token",
        "client_id": minimal_adc["client_id"],
        "client_secret": minimal_adc["client_secret"],
        "refresh_token": minimal_adc["refresh_token"],
    }
    if scopes:
        form["scope"] = " ".join(scopes)

    token_uri = os.environ.get("COLABD_TOKEN_URI", "").strip() or minimal_adc.get("token_uri") or DEFAULT_TOKEN_URI
    req = urllib.request.Request(
        token_uri,
        data=urllib.parse.urlencode(form).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    if not isinstance(data, dict) or not data.get("access_token"):
        raise RuntimeError("OAuth2 token endpoint did not return an access_token")
    access_token = str(data["access_token"])
    granted = [s for s in str(data.get("scope") or "").split() if s]
    try:
        expires_in = int(data["expires_in"]) if data.get("expires_in") is not None else None
    except (TypeError, ValueError):
        expires_in = None
    return access_token, granted, expires_in


def fetch_tokeninfo(
    access_token: str,
    tokeninfo_url: Optional[str] = None,
    timeout: float = 10.0,
) -> Dict[str, Any]:
    """Query Google's OAuth2 tokeninfo endpoint for the exact email & granted scopes."""
    base = (tokeninfo_url or os.environ.get("COLABD_TOKENINFO_URL") or DEFAULT_TOKENINFO_URL).rstrip("?")
    qs = urllib.parse.urlencode({"access_token": access_token})
    req = urllib.request.Request(f"{base}?{qs}", method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else {}


def inspect_minimal_adc_identity_and_scopes(
    minimal_adc: Dict[str, str],
    auth_mode: str = "oauth2",
    timeout: float = 15.0,
    expect_full_drive: bool = False,
) -> Dict[str, Any]:
    """Refresh without restricting scopes and inspect exact email + full granted scopes via tokeninfo."""
    access_token, refresh_scopes, _ = refresh_access_token_from_minimal_adc(
        minimal_adc, scopes=None, timeout=timeout
    )
    info = fetch_tokeninfo(access_token, timeout=timeout)
    email = str(info.get("email") or "").strip().lower()
    ti_scopes = [s for s in str(info.get("scope") or "").split() if s]
    scopes = sorted(set(ti_scopes or refresh_scopes))
    missing_req, missing_opt = _evaluate_scopes(
        scopes, auth_mode, email=email, expect_full_drive=expect_full_drive
    )
    return {
        "email": email,
        "scope_checked": True,
        "scopes": scopes,
        "missing_req": missing_req,
        "missing_opt": missing_opt,
    }


def check_minimal_adc_has_drive_scope(
    minimal_adc: Dict[str, str],
    timeout: float = 15.0,
) -> Tuple[bool, Optional[str], Optional[int]]:
    """Verify whether `minimal_adc`'s refresh_token can mint a full `drive` access token."""
    try:
        access_token, granted, expires_in = refresh_access_token_from_minimal_adc(
            minimal_adc, scopes=[SCOPE_DRIVE_FULL], timeout=timeout
        )
    except Exception:
        return False, None, None

    if SCOPE_DRIVE_FULL in set(granted):
        return True, access_token, expires_in
    try:
        info = fetch_tokeninfo(access_token, timeout=timeout)
        if SCOPE_DRIVE_FULL in set(str(info.get("scope") or "").split()):
            return True, access_token, expires_in
    except Exception:
        pass
    return False, None, None


def probe_drive_api_access(
    access_token: str,
    quota_project_id: str = "",
    drive_api_base: Optional[str] = None,
    timeout: float = 10.0,
) -> Tuple[bool, str]:
    """Verify that `access_token` can actually call Google Drive API v3 (not blocked by HTTP 403 quota project)."""
    if not access_token:
        return False, "empty_token"
    base = (drive_api_base or os.environ.get("COLABD_DRIVE_API_BASE") or DEFAULT_DRIVE_API_BASE).rstrip("/")
    headers = {"Authorization": f"Bearer {access_token}", "User-Agent": "colabd/0.2"}
    qp = quota_project_id.strip()
    if qp:
        headers["X-Goog-User-Project"] = qp
    req = urllib.request.Request(f"{base}/about?fields=user", headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            return (True, "ok") if 200 <= status < 300 else (False, f"http_{status}")
    except urllib.error.HTTPError as exc:
        try:
            low = exc.read().decode("utf-8", errors="replace").lower()
        except Exception:
            low = ""
        if exc.code == 403 and any(marker in low for marker in QUOTA_PROJECT_ERR_MARKERS):
            return False, "quota_project_required"
        if exc.code in (401, 403) and ("insufficient" in low or "invalid_scope" in low):
            return False, "missing_scope"
        return False, f"http_{exc.code}"
    except Exception as exc:
        return False, f"error:{exc}"


def verify_minimal_adc_drive_ready(
    minimal_adc: Dict[str, str],
    timeout: float = 15.0,
) -> Tuple[str, Optional[str], Optional[int], str]:
    """Verify BOTH full `drive` OAuth2 scope AND real Drive API v3 access (quota project check)."""
    has_drive, tok, exp = check_minimal_adc_has_drive_scope(minimal_adc, timeout=timeout)
    if not has_drive or not tok:
        return (
            "missing_scope",
            None,
            None,
            "本地账号凭证尚未授予完整 Google Drive 权限域 (https://www.googleapis.com/auth/drive)",
        )
    if os.environ.get("COLABD_SKIP_DRIVE_API_PROBE") == "1":
        return "ok", tok, exp, "ok"

    qp = str(minimal_adc.get("quota_project_id") or "").strip()
    api_ok, reason = probe_drive_api_access(tok, quota_project_id=qp, timeout=timeout)
    if api_ok:
        return "ok", tok, exp, "ok"
    if reason == "quota_project_required":
        return (
            "quota_project_required",
            None,
            None,
            "当前默认 Cloud SDK 客户端 (764086051850) 调用 drive.googleapis.com 需要设置已启用 Drive API 的 GCP Quota Project "
            "(请在设置 [12]->[6] 配置 DRIVE_QUOTA_PROJECT，或将自建 Desktop OAuth 客户端 JSON 放至 ~/.colab-cli-oauth-config.json)",
        )
    if reason == "missing_scope":
        return (
            "missing_scope",
            None,
            None,
            "本地账号凭证缺少完整 Google Drive 权限域 (https://www.googleapis.com/auth/drive)",
        )
    return "error", None, None, f"Drive API 连通性预检未通过 ({reason})"


def read_tty_or_stdin_line(
    prompt: str,
    *,
    prompt_stream: Any = None,
    use_stdin_env: str = "COLABD_OAUTH_USE_STDIN",
    strip_whitespace: bool = True,
) -> str:
    """Write prompt and read one line from /dev/tty, falling back to sys.stdin."""
    out = prompt_stream if prompt_stream is not None else sys.stderr
    out.write(prompt)
    out.flush()
    if os.environ.get(use_stdin_env) != "1":
        try:
            with open("/dev/tty", "r", encoding="utf-8", errors="replace") as tty:
                line = tty.readline()
                if line == "":
                    raise EOFError("EOF on /dev/tty")
                return line.strip() if strip_whitespace else line.rstrip("\r\n")
        except (FileNotFoundError, OSError):
            pass
    line = sys.stdin.readline()
    if line == "":
        raise EOFError("EOF on stdin")
    return line.strip() if strip_whitespace else line.rstrip("\r\n")


def _read_auth_code_from_user(prompt: str = "Enter the authorization code: ") -> str:
    return read_tty_or_stdin_line(prompt, prompt_stream=sys.stderr, use_stdin_env="COLABD_OAUTH_USE_STDIN", strip_whitespace=True)


class _AutoFlushStream:
    """Thin stream proxy that flushes after every write (e.g. unbuffered auth URL prompts)."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def write(self, data: str) -> int:
        n = self._stream.write(data)
        self._stream.flush()
        return n

    def flush(self) -> None:
        self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def _can_auto_open_browser(open_browser: bool = True) -> bool:
    if not open_browser or os.environ.get("COLABD_NO_OPEN_BROWSER") == "1":
        return False
    browser_env = os.environ.get("BROWSER", "").strip()
    if browser_env in ("/usr/bin/false", "/bin/false", "false"):
        return False
    if (
        sys.platform.startswith("linux")
        and not os.environ.get("DISPLAY")
        and not os.environ.get("WAYLAND_DISPLAY")
        and not browser_env
    ):
        return False
    return True


def _try_open_oauth_browser(url: str) -> bool:
    if not _can_auto_open_browser(True):
        return False
    try:
        from colab_cli.utils import open_url_in_browser  # type: ignore

        return bool(open_url_in_browser(url))
    except Exception:
        return False


def _client_supports_remote_redirect(cfg: Dict[str, Any]) -> bool:
    """Return True if client config supports Google's Cloud SDK remote copy-paste redirect URI."""
    if os.environ.get("COLABD_OAUTH_FORCE_REMOTE") == "1":
        return True
    inner = cfg.get("installed") or cfg.get("web") or {}
    if not isinstance(inner, dict):
        return True
    if str(inner.get("client_id") or "").strip() == DEFAULT_CLOUD_SDK_ADC_CLIENT_ID:
        return True
    redirects = inner.get("redirect_uris")
    if not isinstance(redirects, list) or not redirects or REMOTE_REDIRECT_URI in redirects:
        return True
    return not any(
        isinstance(u, str) and (u.startswith("http://localhost") or u.startswith("http://127.0.0.1"))
        for u in redirects
    )


def run_oauth2_remote_login(
    colab_config_dir: str,
    scopes: Optional[List[str]] = None,
    client_config: Optional[Dict[str, Any]] = None,
    flow_factory: Optional[Callable[[Dict[str, Any], List[str]], Any]] = None,
    input_reader: Optional[Callable[[str], str]] = None,
    browser_opener: Optional[Callable[[str], bool]] = None,
    open_browser: bool = True,
) -> Tuple[bool, str]:
    """Run OAuth2 login and store the resulting token JSON in google-colab-cli's active keyring slot."""
    cfg = client_config if client_config is not None else load_colab_oauth_client_config()
    if not cfg:
        return False, "未找到 google-colab-cli OAuth2 客户端配置 (oauth_config.json)"

    req_scopes = list(scopes) if scopes is not None else resolve_oauth2_login_scopes(cfg)
    if flow_factory is None:
        try:
            from google_auth_oauthlib.flow import InstalledAppFlow  # type: ignore
        except Exception as exc:
            return False, f"缺少 google_auth_oauthlib 依赖: {exc}"
        flow = InstalledAppFlow.from_client_config(cfg, req_scopes)
    else:
        flow = flow_factory(cfg, req_scopes)

    use_remote = _client_supports_remote_redirect(cfg)
    prev_relax = os.environ.get("OAUTHLIB_RELAX_TOKEN_SCOPE")
    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"
    try:
        if not use_remote and hasattr(flow, "run_local_server"):
            sys.stderr.write(
                "\n[自定义 OAuth 客户端] 检测到自定义 Desktop OAuth 客户端，将启动本地回调服务完成全部权限授权...\n"
            )
            sys.stderr.flush()
            effective_open_browser = _can_auto_open_browser(open_browser)
            flushing_err = _AutoFlushStream(sys.stderr)
            try:
                with contextlib.redirect_stdout(flushing_err):
                    try:
                        creds = flow.run_local_server(
                            port=0, prompt="consent", open_browser=effective_open_browser
                        )
                    except webbrowser.Error:
                        if not effective_open_browser:
                            raise
                        sys.stderr.write("(无法自动打开默认浏览器，请手动复制下方链接到浏览器完成授权)\n")
                        sys.stderr.flush()
                        creds = flow.run_local_server(port=0, prompt="consent", open_browser=False)
            except KeyboardInterrupt:
                return False, "用户取消了 OAuth2 授权"
            except Exception as exc:
                return False, f"自定义 OAuth2 本地回调授权失败: {exc}"
        else:
            flow.redirect_uri = REMOTE_REDIRECT_URI
            auth_url, _ = flow.authorization_url(prompt="consent", token_usage="remote")

            sys.stderr.write(f"\nTo authorize colabd / colab-cli, visit this URL in any browser:\n\n  {auth_url}\n\n")
            if open_browser and (browser_opener or _try_open_oauth_browser)(auth_url):
                sys.stderr.write("(已尝试在默认浏览器打开授权页；若未弹出请手动复制上方链接)\n")
            sys.stderr.write("After approving ALL checkboxes, Google will display an authorization code.\n")
            sys.stderr.flush()

            try:
                code = (input_reader or _read_auth_code_from_user)("Enter the authorization code: ").strip()
            except (KeyboardInterrupt, EOFError):
                return False, "用户取消了 OAuth2 授权输入"
            if not code:
                return False, "未输入授权码"
            try:
                flow.fetch_token(code=code)
            except Exception as exc:
                return False, f"交换 OAuth2 授权码失败: {exc}"
            creds = flow.credentials
    finally:
        if prev_relax is None:
            os.environ.pop("OAUTHLIB_RELAX_TOKEN_SCOPE", None)
        else:
            os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = prev_relax

    storage = _write_active_oauth_token(_KeyringAdapter(), colab_config_dir, creds.to_json())
    return True, storage


def _scope_status_label(meta: Dict[str, Any]) -> str:
    m_req = meta.get("missing_required_scopes") or []
    m_opt = meta.get("missing_optional_scopes") or []
    if isinstance(m_req, list) and m_req:
        return "missing:" + ",".join(_short_scope_name(s) for s in m_req)
    if isinstance(m_opt, list) and m_opt:
        return "warn:" + ",".join(_short_scope_name(s) for s in m_opt)
    return "ok" if meta.get("scopes") else "unknown"


def _revoke_token_best_effort(token_json: str) -> bool:
    """Best-effort OAuth2 token revocation against Google's revoke endpoint."""
    try:
        data = json.loads(token_json)
        tok = data.get("refresh_token") or data.get("token") or data.get("access_token")
    except Exception:
        tok = None
    if not tok:
        return False

    test_log = os.environ.get("COLABD_TEST_REVOKE_LOG", "").strip()
    if test_log:
        try:
            with open(test_log, "a", encoding="utf-8") as fh:
                fh.write(f"REVOKE token={tok}\n")
            return True
        except OSError:
            return False

    if os.environ.get("COLABD_KEYRING_FILE", "").strip():
        return True

    try:
        req = urllib.request.Request(
            REVOKE_URL,
            data=urllib.parse.urlencode({"token": tok}).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def _format_meta_field(meta: Dict[str, Any], field: str) -> str:
    val = meta.get(field, "")
    if isinstance(val, list):
        return ",".join(str(x) for x in val)
    return "" if val is None else str(val)


def cmd_canonical_id(args: argparse.Namespace) -> int:
    print(_canonical_id(args.email, args.auth_mode))
    return 0


def cmd_resolve_id(args: argparse.Namespace) -> int:
    found = _resolve_account(args.accounts_dir, args.query)
    if not found:
        return 1
    print(found[1]["id"])
    return 0


def cmd_exists(args: argparse.Namespace) -> int:
    return 0 if _resolve_account(args.accounts_dir, args.query) else 1


def cmd_path(args: argparse.Namespace) -> int:
    found = _resolve_account(args.accounts_dir, args.query)
    if not found:
        return 1
    print(str(found[0]))
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    kr = _KeyringAdapter()
    for pdir, meta in _iter_accounts(args.accounts_dir):
        acc_id = str(meta["id"])
        dir_key = str(meta.get("dir_key") or pdir.name)
        mode = str(meta.get("auth_mode") or "oauth2")
        has_cred = (
            (pdir / "adc.json").is_file()
            if mode == "adc"
            else bool(_read_profile_oauth_token(kr, pdir, dir_key, acc_id))
        )
        sessions = _parse_sessions_file(pdir / "sessions.json")
        fields = [
            _sanitize_tsv(acc_id),
            _sanitize_tsv(mode),
            _sanitize_tsv(str(meta.get("email") or "")),
            _sanitize_tsv(str(meta.get("note") or "")),
            "1" if has_cred else "0",
            _sanitize_tsv(_scope_status_label(meta)),
            str(len(sessions)),
            _sanitize_tsv(",".join(row[0] for row in sessions)),
            _sanitize_tsv(str(meta.get("updated_at") or "")),
        ]
        print(FIELD_SEP.join(fields))
    return 0


def cmd_meta_get(args: argparse.Namespace) -> int:
    found = _resolve_account(args.accounts_dir, args.query)
    if not found:
        return 1
    print(_format_meta_field(found[1], args.field))
    return 0


def cmd_meta_fields(args: argparse.Namespace) -> int:
    found = _resolve_account(args.accounts_dir, args.query)
    if not found:
        return 1
    print(FIELD_SEP.join(_sanitize_tsv(_format_meta_field(found[1], f)) for f in args.fields))
    return 0


def cmd_meta_set(args: argparse.Namespace) -> int:
    found = _resolve_account(args.accounts_dir, args.query)
    if not found:
        print(f"Account not found: {args.query}", file=sys.stderr)
        return 1
    pdir, meta = found
    if args.note is not None:
        meta["note"] = args.note.strip()
    if args.scopes_csv is not None:
        meta["scopes"] = [s for s in args.scopes_csv.split(",") if s]
    if args.missing_req_csv is not None:
        meta["missing_required_scopes"] = [s for s in args.missing_req_csv.split(",") if s]
    if args.missing_opt_csv is not None:
        meta["missing_optional_scopes"] = [s for s in args.missing_opt_csv.split(",") if s]
    _save_meta(pdir, meta)
    return 0


def cmd_parse_whoami(args: argparse.Namespace) -> int:
    text = sys.stdin.read() if args.text == "-" else args.text
    info = _parse_whoami_output(
        text,
        args.auth_mode,
        args.adc_file,
        extra_scopes=args.extra_scope,
        expect_full_drive=bool(getattr(args, "expect_full_drive", False)),
    )
    print(_format_identity_row(info))
    return 0


def cmd_adc_extract_email(args: argparse.Namespace) -> int:
    email = _extract_adc_email(args.adc_file)
    if not email:
        return 1
    print(email)
    return 0


def cmd_oauth_has_active(args: argparse.Namespace) -> int:
    token, source = _read_active_oauth_token(_KeyringAdapter(), args.colab_config_dir)
    print(source)
    return 0 if token else 1


def cmd_oauth_export_active(args: argparse.Namespace) -> int:
    token, _ = _read_active_oauth_token(_KeyringAdapter(), args.colab_config_dir)
    if not token:
        return 1
    _atomic_write_private(pathlib.Path(args.dest_file), token)
    return 0


def cmd_oauth_import_active(args: argparse.Namespace) -> int:
    src = pathlib.Path(args.src_file)
    if not src.is_file():
        return 1
    token = src.read_text(encoding="utf-8").strip()
    if not token:
        return 1
    print(_write_active_oauth_token(_KeyringAdapter(), args.colab_config_dir, token))
    return 0


def cmd_oauth_clear_active(args: argparse.Namespace) -> int:
    kr = _KeyringAdapter()
    if args.revoke:
        token, _ = _read_active_oauth_token(kr, args.colab_config_dir)
        if token:
            _revoke_token_best_effort(token)
    ok = kr.delete(COLAB_KEYRING_SERVICE, COLAB_KEYRING_USER)
    legacy = _legacy_token_path(args.colab_config_dir)
    had_legacy = legacy.exists()
    _remove_file_quiet(legacy)
    return 0 if (ok or (had_legacy and not legacy.exists())) else 1


def _find_or_prepare_identity_dir(
    accounts_dir: str, email: str, auth_mode: str
) -> Tuple[pathlib.Path, Dict[str, Any], str, str, bool]:
    norm_email = _normalize_email(email)
    acc_id = _canonical_id(norm_email, auth_mode)
    for existing_dir, existing_meta in _iter_accounts(accounts_dir):
        if (
            str(existing_meta.get("email") or "").strip().lower() == norm_email
            and str(existing_meta.get("auth_mode") or "oauth2") == auth_mode
        ):
            dir_key = str(existing_meta.get("dir_key") or existing_dir.name)
            return existing_dir, existing_meta, acc_id, dir_key, True

    dir_key = _dir_key_for(norm_email, auth_mode)
    return pathlib.Path(accounts_dir) / dir_key, {}, acc_id, dir_key, False


def _finalize_account_save(
    pdir: pathlib.Path,
    meta: Dict[str, Any],
    acc_id: str,
    dir_key: str,
    email: str,
    auth_mode: str,
    storage: str,
    existed: bool,
    args: argparse.Namespace,
) -> int:
    meta.update(
        {
            "id": acc_id,
            "dir_key": dir_key,
            "email": _normalize_email(email),
            "auth_mode": auth_mode,
            "storage": storage,
        }
    )
    if args.note is not None and args.note != "":
        meta["note"] = args.note.strip()
    else:
        meta.setdefault("note", "")
    if args.scopes_csv:
        meta["scopes"] = [s for s in args.scopes_csv.split(",") if s]
    if args.missing_req_csv is not None:
        meta["missing_required_scopes"] = [s for s in args.missing_req_csv.split(",") if s]
    if args.missing_opt_csv is not None:
        meta["missing_optional_scopes"] = [s for s in args.missing_opt_csv.split(",") if s]
    _save_meta(pdir, meta)
    print(f"{'updated' if existed else 'created'}\t{acc_id}\t{storage}")
    return 0


def cmd_oauth_save_account(args: argparse.Namespace) -> int:
    kr = _KeyringAdapter()
    token, _ = _read_active_oauth_token(kr, args.colab_config_dir)
    if not token:
        print("No active OAuth2 token found to save.", file=sys.stderr)
        return 1

    pdir, meta, acc_id, dir_key, existed = _find_or_prepare_identity_dir(args.accounts_dir, args.email, "oauth2")
    _ensure_private_dir(pdir)
    fallback_file = pdir / "oauth_token.json"
    if kr.set(PROFILE_KEYRING_SERVICE, PROFILE_KEYRING_USER_PREFIX + dir_key, token):
        storage = "keyring"
        _remove_file_quiet(fallback_file)
    else:
        _atomic_write_private(fallback_file, token)
        storage = "file"
    return _finalize_account_save(pdir, meta, acc_id, dir_key, args.email, "oauth2", storage, existed, args)


def cmd_oauth_activate_account(args: argparse.Namespace) -> int:
    found = _resolve_account(args.accounts_dir, args.query)
    if not found:
        print(f"Account not found: {args.query}", file=sys.stderr)
        return 1
    pdir, meta = found
    dir_key = str(meta.get("dir_key") or pdir.name)
    acc_id = str(meta["id"])

    kr = _KeyringAdapter()
    token = _read_profile_oauth_token(kr, pdir, dir_key, acc_id)
    if not token:
        print(f"No saved OAuth2 token found for account '{acc_id}'.", file=sys.stderr)
        return 1
    print(_write_active_oauth_token(kr, args.colab_config_dir, token))
    return 0


def cmd_adc_save_account(args: argparse.Namespace) -> int:
    src = pathlib.Path(os.path.expanduser(args.src_adc_file))
    if not src.is_file():
        print(f"ADC credentials file not found: {src}", file=sys.stderr)
        return 1
    raw = src.read_text(encoding="utf-8")
    try:
        if not isinstance(json.loads(raw), dict):
            raise ValueError("ADC file is not a JSON object.")
    except Exception as exc:
        print(f"Invalid ADC credentials JSON: {exc}", file=sys.stderr)
        return 1

    pdir, meta, acc_id, dir_key, existed = _find_or_prepare_identity_dir(args.accounts_dir, args.email, "adc")
    _ensure_private_dir(pdir)
    _atomic_write_private(pdir / "adc.json", raw)
    return _finalize_account_save(pdir, meta, acc_id, dir_key, args.email, "adc", "file", existed, args)


def cmd_delete_account(args: argparse.Namespace) -> int:
    found = _resolve_account(args.accounts_dir, args.query)
    if not found:
        return 0
    pdir, meta = found
    dir_key = str(meta.get("dir_key") or pdir.name)
    acc_id = str(meta["id"])
    kr = _KeyringAdapter()
    if args.revoke and str(meta.get("auth_mode") or "oauth2") == "oauth2":
        tok = _read_profile_oauth_token(kr, pdir, dir_key, acc_id)
        if tok:
            _revoke_token_best_effort(tok)
    _delete_profile_keyring_entries(kr, dir_key, acc_id)
    if pdir.exists():
        shutil.rmtree(pdir)
    return 0


def cmd_purge_all_keyrings(args: argparse.Namespace) -> int:
    kr = _KeyringAdapter()
    for pdir, meta in _iter_accounts(args.accounts_dir):
        _delete_profile_keyring_entries(kr, str(meta.get("dir_key") or pdir.name), str(meta["id"]))
    return 0


def cmd_oauth_peek_active_email(args: argparse.Namespace) -> int:
    tok, _ = _read_active_oauth_token(_KeyringAdapter(), args.colab_config_dir)
    if not tok:
        return 1
    try:
        data = json.loads(tok)
        if isinstance(data, dict):
            email = str(data.get("email") or "").strip().lower()
            if email and "@" in email:
                print(email)
                return 0
    except Exception:
        pass
    return 1


def load_active_minimal_adc(
    auth_mode: str,
    colab_config_dir: str,
    adc_file: str = "",
) -> Optional[Dict[str, str]]:
    """Load local active OAuth2 or ADC credentials as a stripped minimal authorized_user dict."""
    if auth_mode == "adc":
        src = adc_file or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
        if not src:
            src = str(
                pathlib.Path(os.environ.get("CLOUDSDK_CONFIG", "~/.config/gcloud")).expanduser()
                / "application_default_credentials.json"
            )
        raw = _read_json_dict(pathlib.Path(os.path.expanduser(src)))
        return build_minimal_authorized_user_dict(raw) if raw else None

    tok, _ = _read_active_oauth_token(_KeyringAdapter(), colab_config_dir)
    if not tok:
        return None
    try:
        raw = json.loads(tok)
    except Exception:
        return None
    return build_minimal_authorized_user_dict(raw, fallback_client_config=load_colab_oauth_client_config())


def cmd_oauth_client_info(args: argparse.Namespace) -> int:
    cfg, kind, custom_path = load_colab_oauth_client_config_with_meta(
        getattr(args, "config_path", "") or None
    )
    requests_full_drive = "1" if SCOPE_DRIVE_FULL in resolve_oauth2_login_scopes(cfg) else "0"
    print(FIELD_SEP.join([_sanitize_tsv(kind), requests_full_drive, _sanitize_tsv(custom_path or "")]))
    return 0


def cmd_oauth_login(args: argparse.Namespace) -> int:
    ok, detail = run_oauth2_remote_login(
        colab_config_dir=args.colab_config_dir,
        open_browser=not args.no_open_browser,
    )
    if not ok:
        print(detail, file=sys.stderr)
        return 1
    if not getattr(args, "quiet", False):
        print(detail)
    return 0


def cmd_oauth_inspect_active(args: argparse.Namespace) -> int:
    minimal = load_active_minimal_adc("oauth2", args.colab_config_dir)
    if not minimal:
        return 1
    try:
        info = inspect_minimal_adc_identity_and_scopes(
            minimal,
            auth_mode="oauth2",
            timeout=args.timeout,
            expect_full_drive=bool(getattr(args, "expect_full_drive", False)),
        )
    except Exception as exc:
        print(f"Failed to inspect active OAuth2 token: {exc}", file=sys.stderr)
        return 1
    print(_format_identity_row(info))
    return 0


def cmd_oauth_check_drive_scope(args: argparse.Namespace) -> int:
    minimal = load_active_minimal_adc("oauth2", args.colab_config_dir)
    if not minimal:
        return 1
    if getattr(args, "skip_default_client", False):
        override = os.environ.get("COLABD_OAUTH_REQUEST_FULL_DRIVE", "").strip().lower()
        if minimal.get("client_id") == DEFAULT_CLOUD_SDK_ADC_CLIENT_ID and override not in ("1", "true", "yes"):
            return 1
    has_drive, _tok, _exp = check_minimal_adc_has_drive_scope(minimal, timeout=args.timeout)
    return 0 if has_drive else 1


def cmd_adc_check_drive_scope(args: argparse.Namespace) -> int:
    minimal = load_active_minimal_adc("adc", args.colab_config_dir, adc_file=args.adc_file)
    if not minimal:
        return 1
    has_drive, _tok, _exp = check_minimal_adc_has_drive_scope(minimal, timeout=args.timeout)
    return 0 if has_drive else 1


def cmd_sessions_list(args: argparse.Namespace) -> int:
    for row in _parse_sessions_file(pathlib.Path(os.path.expanduser(args.sessions_file))):
        print("\t".join(_sanitize_tsv(col) for col in row))
    return 0


def cmd_sessions_clear(args: argparse.Namespace) -> int:
    path = pathlib.Path(os.path.expanduser(args.sessions_file))
    _remove_file_quiet(path)
    _remove_file_quiet(pathlib.Path(f"{path}.lock"))
    return 0


def cmd_sessions_migrate(args: argparse.Namespace) -> int:
    src = pathlib.Path(os.path.expanduser(args.src_file))
    dst = pathlib.Path(os.path.expanduser(args.dst_file))
    if src.resolve() == dst.resolve() or not _parse_sessions_file(src):
        return 0
    if _parse_sessions_file(dst):
        src_data = _read_json_dict(src)
        dst_data = _read_json_dict(dst)
        if not src_data or not dst_data:
            return 1
        for k, v in src_data.items():
            dst_data.setdefault(k, v)
        _atomic_write_private(dst, json.dumps(dst_data, indent=2) + "\n")
    else:
        _atomic_write_private(dst, src.read_text(encoding="utf-8"))
    _remove_file_quiet(src)
    _remove_file_quiet(pathlib.Path(f"{src}.lock"))
    return 0


def cmd_unassign_orphan(args: argparse.Namespace) -> int:
    if args.adc_file:
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = os.path.expanduser(args.adc_file)
    os.environ["BROWSER"] = "/usr/bin/false"
    try:
        from colab_cli.auth import AuthProvider, get_credentials  # type: ignore
        from colab_cli.client import Client, Prod  # type: ignore
    except Exception as exc:
        print(f"Cannot import colab_cli to unassign orphan runtime: {exc}", file=sys.stderr)
        return 1

    old_stdin = sys.stdin
    try:
        with open(os.devnull, "r", encoding="utf-8") as devnull:
            sys.stdin = devnull
            provider = AuthProvider.ADC if args.auth_mode == "adc" else AuthProvider.OAUTH2
            Client(Prod(), get_credentials(provider=provider)).unassign(args.endpoint)
        return 0
    except BaseException as exc:
        print(f"Failed to unassign orphan endpoint '{args.endpoint}': {exc}", file=sys.stderr)
        return 1
    finally:
        sys.stdin = old_stdin


def _add_scope_meta_args(p: argparse.ArgumentParser, scopes_default: Optional[str]) -> None:
    p.add_argument("--note", default=None)
    p.add_argument("--scopes-csv", default=scopes_default)
    p.add_argument("--missing-req-csv", default=None)
    p.add_argument("--missing-opt-csv", default=None)


def build_parser() -> argparse.ArgumentParser:
    default_colab_dir = os.environ.get("COLAB_CLI_CONFIG_DIR", "~/.config/colab-cli")
    parser = argparse.ArgumentParser(description="colabd identity-based multi-account store")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add(name: str, func: Callable[[argparse.Namespace], int], *pos_args: str, colab_dir: bool = False) -> argparse.ArgumentParser:
        p = sub.add_parser(name)
        for arg in pos_args:
            p.add_argument(arg)
        if colab_dir:
            p.add_argument("--colab-config-dir", default=default_colab_dir)
        p.set_defaults(func=func)
        return p

    p = add("canonical-id", cmd_canonical_id, "email")
    p.add_argument("auth_mode", choices=["oauth2", "adc"])

    add("resolve-id", cmd_resolve_id, "accounts_dir", "query")
    add("exists", cmd_exists, "accounts_dir", "query")
    add("path", cmd_path, "accounts_dir", "query")
    add("list", cmd_list, "accounts_dir")
    add("meta-get", cmd_meta_get, "accounts_dir", "query", "field")

    p = add("meta-fields", cmd_meta_fields, "accounts_dir", "query")
    p.add_argument("fields", nargs="+")

    p = add("meta-set", cmd_meta_set, "accounts_dir", "query")
    _add_scope_meta_args(p, scopes_default=None)

    p = add("parse-whoami", cmd_parse_whoami)
    p.add_argument("auth_mode", choices=["oauth2", "adc"])
    p.add_argument("text")
    p.add_argument("--adc-file", default="")
    p.add_argument("--extra-scope", action="append", default=[])
    p.add_argument("--expect-full-drive", action="store_true")

    add("adc-extract-email", cmd_adc_extract_email, "adc_file")
    add("oauth-has-active", cmd_oauth_has_active, colab_dir=True)
    add("oauth-export-active", cmd_oauth_export_active, "dest_file", colab_dir=True)
    add("oauth-import-active", cmd_oauth_import_active, "src_file", colab_dir=True)
    add("oauth-clear-active", cmd_oauth_clear_active, colab_dir=True).add_argument("--revoke", action="store_true")

    p = add("oauth-save-account", cmd_oauth_save_account, "accounts_dir", "email", colab_dir=True)
    _add_scope_meta_args(p, scopes_default="")

    add("oauth-activate-account", cmd_oauth_activate_account, "accounts_dir", "query", colab_dir=True)

    p = add("adc-save-account", cmd_adc_save_account, "accounts_dir", "email", "src_adc_file")
    _add_scope_meta_args(p, scopes_default="")

    add("delete-account", cmd_delete_account, "accounts_dir", "query").add_argument("--revoke", action="store_true")
    add("purge-all-keyrings", cmd_purge_all_keyrings, "accounts_dir")
    add("oauth-peek-active-email", cmd_oauth_peek_active_email, colab_dir=True)
    add("oauth-client-info", cmd_oauth_client_info).add_argument("--config-path", default="")

    p = add("oauth-login", cmd_oauth_login, colab_dir=True)
    p.add_argument("--no-open-browser", action="store_true")
    p.add_argument("--quiet", action="store_true")

    p = add("oauth-inspect-active", cmd_oauth_inspect_active, colab_dir=True)
    p.add_argument("--timeout", type=float, default=15.0)
    p.add_argument("--expect-full-drive", action="store_true")

    p = add("oauth-check-drive-scope", cmd_oauth_check_drive_scope, colab_dir=True)
    p.add_argument("--timeout", type=float, default=15.0)
    p.add_argument("--skip-default-client", action="store_true")

    p = add("adc-check-drive-scope", cmd_adc_check_drive_scope, "adc_file", colab_dir=True)
    p.add_argument("--timeout", type=float, default=15.0)

    add("sessions-list", cmd_sessions_list, "sessions_file")
    add("sessions-clear", cmd_sessions_clear, "sessions_file")
    add("sessions-migrate", cmd_sessions_migrate, "src_file", "dst_file")

    p = add("unassign-orphan", cmd_unassign_orphan)
    p.add_argument("auth_mode", choices=["oauth2", "adc"])
    p.add_argument("endpoint")
    p.add_argument("--adc-file", default="")

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return int(args.func(args))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
