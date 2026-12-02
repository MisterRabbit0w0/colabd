#!/usr/bin/env python3
"""
colabd remote VM Google / Drive OAuth, silent ADC provisioning, and rclone Drive mount helper.

Capabilities:
  1. Fixes upstream google-colab-cli v0.8.0's broken `colab auth` stdin_hook
     (which dumps a raw Jupyter `input_request` dict and hangs without sending `input_reply`).
  2. Verifies REAL full Google Drive scope (`https://www.googleapis.com/auth/drive`) on VM
     credentials instead of relying on `google.auth.default(scopes=...)` (which ignores
     `scopes` for user credentials and causes false positives).
  3. Silently provisions stripped minimal `authorized_user` ADC credentials from the user's
     single local CLI login (OAuth2 keyring or ADC) onto the remote VM without leaking
     `refresh_token` into unredacted `colab-cli/history/*.jsonl` or IPython `history.sqlite`,
     persisting across Jupyter kernel restarts.
  4. Silently mounts Google Drive at `/content/drive/MyDrive` via `rclone mount` using the
     provisioned OAuth credentials (bypassing interactive `colab drivemount` / `dfs_ephemeral`).
  5. Always shuts down its ephemeral remote Jupyter kernel on exit (`shutdown_kernel=True`)
     so zero idle kernels are leaked on the Colab VM.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import inspect
import json
import os
import pathlib
import re
import secrets
import sys
import tempfile
from typing import Any, Callable, Dict, List, Optional, Tuple

_LIB_DIR = pathlib.Path(__file__).resolve().parent
if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))

import account_store  # noqa: E402


DEFAULT_TIMEOUT_SEC = 600.0
DEFAULT_MOUNT_TIMEOUT_SEC = 180.0
OAUTH_URL_RE = re.compile(r"https://[^\s'\"<>]+")

DRIVE_FULL_SCOPE = "https://www.googleapis.com/auth/drive"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_LOCAL_DRIVE_SCOPE_MISSING = 3
EXIT_LOCAL_CREDS_UNAVAILABLE = 4
EXIT_DRIVE_QUOTA_PROJECT_REQUIRED = 5

_REMOTE_CHECK_TEMPLATE = r"""
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
_DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
_DEFAULT_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
_DEFAULT_DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
_DEFAULT_QUOTA_PROJECT = __COLABD_DEFAULT_QUOTA_PROJECT__

def _colabd_token_has_drive_scope(access_token):
    if not access_token:
        return False
    base = (os.environ.get("COLABD_TOKENINFO_URL") or _DEFAULT_TOKENINFO_URL).rstrip("?")
    qs = urllib.parse.urlencode({"access_token": access_token})
    try:
        req = urllib.request.Request(f"{base}?{qs}", method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            info = json.loads(resp.read().decode("utf-8", errors="replace"))
        if isinstance(info, dict):
            scopes = set(str(info.get("scope") or "").split())
            return _DRIVE_SCOPE in scopes
    except Exception:
        return False
    return False

def _colabd_probe_drive_api(access_token, quota_project_id=""):
    if not access_token:
        return "missing"
    if os.environ.get("COLABD_SKIP_DRIVE_API_PROBE") == "1":
        return "ok"
    base = (os.environ.get("COLABD_DRIVE_API_BASE") or _DEFAULT_DRIVE_API_BASE).rstrip("/")
    headers = {"Authorization": f"Bearer {access_token}", "User-Agent": "colabd/0.2"}
    qp = str(quota_project_id or "").strip()
    if qp:
        headers["X-Goog-User-Project"] = qp
    req = urllib.request.Request(f"{base}/about?fields=user", headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if 200 <= getattr(resp, "status", 200) < 300:
                return "ok"
            return "error"
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace").lower()
        except Exception:
            body = ""
        if exc.code == 403 and any(
            m in body for m in ("quota project", "has not been used in project", "accessnotconfigured", "service_disabled", "x-goog-user-project")
        ):
            return "quota_project_required"
        return "error"
    except Exception:
        return "error"

def _colabd_check_authorized_user_file(cand):
    if not cand or not cand.is_file():
        return "missing"
    try:
        raw = json.loads(cand.read_text(encoding="utf-8"))
    except Exception:
        return "missing"
    if not isinstance(raw, dict):
        return "missing"
    ctype = str(raw.get("type") or "").strip()
    if ctype and ctype != "authorized_user":
        return "missing"
    client_id = str(raw.get("client_id") or "").strip()
    client_secret = str(raw.get("client_secret") or "").strip()
    refresh_token = str(raw.get("refresh_token") or "").strip()
    if not (client_id and client_secret and refresh_token):
        return "missing"
    token_uri = (
        os.environ.get("COLABD_TOKEN_URI", "").strip()
        or str(raw.get("token_uri") or "").strip()
        or _DEFAULT_TOKEN_URI
    )
    quota_project_id = (
        os.environ.get("COLABD_DRIVE_QUOTA_PROJECT", "").strip()
        or os.environ.get("GOOGLE_CLOUD_QUOTA_PROJECT", "").strip()
        or _DEFAULT_QUOTA_PROJECT
        or str(raw.get("quota_project_id") or "").strip()
    )
    form = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "scope": _DRIVE_SCOPE,
        }
    ).encode("utf-8")
    try:
        req = urllib.request.Request(
            token_uri,
            data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return "missing"
    if not isinstance(data, dict) or not data.get("access_token"):
        return "missing"
    tok = str(data["access_token"])
    granted = set(str(data.get("scope") or "").split())
    if _DRIVE_SCOPE not in granted and not _colabd_token_has_drive_scope(tok):
        return "missing"
    return _colabd_probe_drive_api(tok, quota_project_id=quota_project_id)

def _colabd_check_vm_drive_auth():
    saw_quota_err = False
    # 1. Explicit authorized_user ADC files on disk (strips downgraded token/expiry/scopes)
    env_adc = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    vm_adc = os.environ.get("COLABD_VM_ADC_FILE", "/content/.config/application_default_credentials.json").strip()
    candidates = []
    if env_adc:
        candidates.append(Path(os.path.expanduser(env_adc)))
    if vm_adc:
        candidates.append(Path(os.path.expanduser(vm_adc)))
    candidates.append(Path.home() / ".config" / "gcloud" / "application_default_credentials.json")

    seen = set()
    for cand in candidates:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        st = _colabd_check_authorized_user_file(cand)
        if st == "ok":
            print("COLABD_VM_DRIVE_AUTH_OK")
            return
        if st == "quota_project_required":
            saw_quota_err = True

    # 2. Standard ADC chain (service accounts / metadata server / non-user creds) — MUST verify real drive scope & API!
    try:
        import google.auth
        from google.auth.transport.requests import Request
        os.environ.setdefault("GCE_METADATA_TIMEOUT", "1")
        _orig_gce = None
        _meta_mod = None
        _orig_proj = None
        _csdk_mod = None
        if sys.platform != "linux" and not os.environ.get("GCE_METADATA_HOST"):
            try:
                from google.auth.compute_engine import _metadata as _meta_mod
                _orig_gce = getattr(_meta_mod, "is_on_gce", None)
                if _orig_gce is not None:
                    _meta_mod.is_on_gce = lambda *a, **kw: False
            except Exception:
                _meta_mod = None
        try:
            from google.auth import _cloud_sdk as _csdk_mod
            _orig_proj = getattr(_csdk_mod, "get_project_id", None)
            if _orig_proj is not None:
                _csdk_mod.get_project_id = lambda: None
        except Exception:
            _csdk_mod = None
        try:
            creds, _ = google.auth.default(scopes=[_DRIVE_SCOPE])
        finally:
            if _meta_mod is not None and _orig_gce is not None:
                _meta_mod.is_on_gce = _orig_gce
            if _csdk_mod is not None and _orig_proj is not None:
                _csdk_mod.get_project_id = _orig_proj
        if not creds.valid or not creds.token:
            creds.refresh(Request())
        granted = set(getattr(creds, "granted_scopes", None) or [])
        qp = (
            os.environ.get("COLABD_DRIVE_QUOTA_PROJECT", "").strip()
            or os.environ.get("GOOGLE_CLOUD_QUOTA_PROJECT", "").strip()
            or _DEFAULT_QUOTA_PROJECT
            or str(getattr(creds, "quota_project_id", "") or "").strip()
        )
        if creds.token and (_DRIVE_SCOPE in granted or _colabd_token_has_drive_scope(str(creds.token))):
            st = _colabd_probe_drive_api(str(creds.token), quota_project_id=qp)
            if st == "ok":
                print("COLABD_VM_DRIVE_AUTH_OK")
                return
            if st == "quota_project_required":
                saw_quota_err = True
    except Exception:
        pass

    # 3. gcloud CLI fallback — MUST verify real drive scope via tokeninfo & Drive API!
    if os.environ.get("COLABD_DISABLE_GCLOUD_TOKEN_FALLBACK") != "1" and shutil.which("gcloud"):
        try:
            tok = subprocess.check_output(
                ["gcloud", "auth", "print-access-token"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=15,
            ).strip()
            qp = (
                os.environ.get("COLABD_DRIVE_QUOTA_PROJECT", "").strip()
                or os.environ.get("GOOGLE_CLOUD_QUOTA_PROJECT", "").strip()
                or _DEFAULT_QUOTA_PROJECT
            )
            if tok and _colabd_token_has_drive_scope(tok):
                st = _colabd_probe_drive_api(tok, quota_project_id=qp)
                if st == "ok":
                    print("COLABD_VM_DRIVE_AUTH_OK")
                    return
                if st == "quota_project_required":
                    saw_quota_err = True
        except Exception:
            pass

    if saw_quota_err:
        print("COLABD_VM_DRIVE_AUTH_QUOTA_PROJECT_REQUIRED")
    else:
        print("COLABD_VM_DRIVE_AUTH_MISSING")

_colabd_check_vm_drive_auth()
"""


def _sanitize_quota_project(quota_project_id: Any) -> str:
    return str(quota_project_id or "").replace("\r", "").replace("\n", "").strip()


def build_remote_check_code(quota_project_id: str = "") -> str:
    """Build remote VM script verifying real full Drive scope & Drive API access."""
    qp = _sanitize_quota_project(quota_project_id)
    return _REMOTE_CHECK_TEMPLATE.replace("__COLABD_DEFAULT_QUOTA_PROJECT__", repr(qp), 1)


REMOTE_CHECK_CODE = build_remote_check_code()

REMOTE_AUTH_CODE = (
    "import os\n"
    "os.environ['USE_AUTH_EPHEM'] = '0'\n"
    "from google.colab import auth\n"
    "auth.authenticate_user()\n"
)


def _build_remote_install_from_stage_code(stage_abs_path: str, stage_rel_path: str = "") -> str:
    """Build secret-free remote code that installs a staged ADC file to persistent 0600 paths."""
    return (
        "import json, os, tempfile\n"
        "from pathlib import Path\n"
        f"_stage_cands = [Path({stage_abs_path!r})]\n"
        + (f"_stage_cands.append(Path.cwd() / {stage_rel_path!r})\n" if stage_rel_path else "")
        + "_stage = next((p for p in _stage_cands if p.is_file()), _stage_cands[0])\n"
        "def _write_private(dst: Path, raw: bytes) -> None:\n"
        "    dst.parent.mkdir(parents=True, exist_ok=True)\n"
        "    try:\n"
        "        os.chmod(dst.parent, 0o700)\n"
        "    except OSError:\n"
        "        pass\n"
        "    fd, tmp_name = tempfile.mkstemp(prefix='.adc.', dir=str(dst.parent))\n"
        "    try:\n"
        "        os.chmod(tmp_name, 0o600)\n"
        "        with os.fdopen(fd, 'wb') as fh:\n"
        "            fh.write(raw)\n"
        "            fh.flush()\n"
        "            os.fsync(fh.fileno())\n"
        "        os.replace(tmp_name, dst)\n"
        "        os.chmod(dst, 0o600)\n"
        "    except BaseException:\n"
        "        try:\n"
        "            os.unlink(tmp_name)\n"
        "        except OSError:\n"
        "            pass\n"
        "        raise\n"
        "try:\n"
        "    _raw = _stage.read_bytes()\n"
        "    _parsed = json.loads(_raw.decode('utf-8'))\n"
        "    assert isinstance(_parsed, dict) and _parsed.get('refresh_token')\n"
        "    _vm_adc = Path(os.environ.get('COLABD_VM_ADC_FILE', '/content/.config/application_default_credentials.json'))\n"
        "    _gcloud_adc = Path.home() / '.config' / 'gcloud' / 'application_default_credentials.json'\n"
        "    _write_private(_vm_adc, _raw)\n"
        "    if _gcloud_adc != _vm_adc:\n"
        "        _write_private(_gcloud_adc, _raw)\n"
        "    print('COLABD_ADC_PROVISIONED_OK')\n"
        "finally:\n"
        "    for _cand in _stage_cands:\n"
        "        try:\n"
        "            _cand.unlink(missing_ok=True)\n"
        "        except OSError:\n"
        "            pass\n"
    )


def _build_remote_install_inline_code(minimal_adc: Dict[str, str]) -> str:
    """Fallback remote ADC installer (used only when ContentsClient upload is unavailable).

    Always executed with `store_history=False` on a `history=None` runtime so secrets
    never enter `colab-cli/history/*.jsonl` or IPython `history.sqlite`.
    """
    b64_payload = base64.b64encode(json.dumps(minimal_adc).encode("utf-8")).decode("ascii")
    return (
        "import base64, os, tempfile\n"
        "from pathlib import Path\n"
        "def _write_private(dst: Path, raw: bytes) -> None:\n"
        "    dst.parent.mkdir(parents=True, exist_ok=True)\n"
        "    try:\n"
        "        os.chmod(dst.parent, 0o700)\n"
        "    except OSError:\n"
        "        pass\n"
        "    fd, tmp_name = tempfile.mkstemp(prefix='.adc.', dir=str(dst.parent))\n"
        "    try:\n"
        "        os.chmod(tmp_name, 0o600)\n"
        "        with os.fdopen(fd, 'wb') as fh:\n"
        "            fh.write(raw)\n"
        "            fh.flush()\n"
        "            os.fsync(fh.fileno())\n"
        "        os.replace(tmp_name, dst)\n"
        "        os.chmod(dst, 0o600)\n"
        "    except BaseException:\n"
        "        try:\n"
        "            os.unlink(tmp_name)\n"
        "        except OSError:\n"
        "            pass\n"
        "        raise\n"
        f"_raw = base64.b64decode({b64_payload!r})\n"
        "_vm_adc = Path(os.environ.get('COLABD_VM_ADC_FILE', '/content/.config/application_default_credentials.json'))\n"
        "_gcloud_adc = Path.home() / '.config' / 'gcloud' / 'application_default_credentials.json'\n"
        "_write_private(_vm_adc, _raw)\n"
        "if _gcloud_adc != _vm_adc:\n"
        "    _write_private(_gcloud_adc, _raw)\n"
        "print('COLABD_ADC_PROVISIONED_OK')\n"
    )


def build_remote_rclone_mount_code(
    mount_point: str = "/content/drive/MyDrive",
    quota_project_id: str = "",
) -> str:
    """Build remote VM script that mounts Google Drive at `mount_point` via `rclone mount`."""
    qp = _sanitize_quota_project(quota_project_id)
    return f"""
import datetime
import errno
import io
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

_MOUNT_POINT = Path({mount_point!r})
_DEFAULT_QUOTA_PROJECT = {qp!r}
_DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
_DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
_DEFAULT_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
_DEFAULT_DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
_ARCH = platform.machine().lower()
_RCLONE_ARCH = "arm64" if _ARCH in ("aarch64", "arm64") else "amd64"
_RCLONE_ZIP_URL = os.environ.get("COLABD_RCLONE_ZIP_URL", f"https://downloads.rclone.org/rclone-current-linux-{{_RCLONE_ARCH}}.zip")
_RCLONE_CFG_DIR = Path(os.environ.get("COLABD_RCLONE_CONFIG_DIR", "/content/.config/rclone"))
_RCLONE_CACHE_DIR = Path(os.environ.get("COLABD_RCLONE_CACHE_DIR", "/content/.cache/rclone"))
_FUSE_DEV = Path(os.environ.get("COLABD_FUSE_DEV", "/dev/fuse"))
_RCLONE_INSTALL_PATH = Path(os.environ.get("COLABD_RCLONE_BIN_TARGET", "/usr/local/bin/rclone"))

def _write_private_text(dst: Path, text: str) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(dst.parent, 0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=".rc.", dir=str(dst.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, dst)
        os.chmod(dst, 0o600)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

def _is_healthy_mount(mp: Path) -> bool:
    try:
        if not mp.is_dir():
            return False
        if not (os.path.ismount(str(mp)) or os.path.ismount(str(mp.parent))):
            return False
        os.listdir(str(mp))
        return True
    except OSError:
        return False

def _cleanup_stale_mount(mp: Path) -> None:
    stale = False
    try:
        os.stat(str(mp))
        if os.path.ismount(str(mp)):
            try:
                os.listdir(str(mp))
            except OSError:
                stale = True
    except OSError as exc:
        if exc.errno in (errno.ENOTCONN, errno.EIO, errno.ESTALE):
            stale = True
    if not stale:
        return
    for cmd in (
        ["fusermount3", "-uz", str(mp)],
        ["fusermount", "-uz", str(mp)],
        ["umount", "-l", str(mp)],
    ):
        if shutil.which(cmd[0]):
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    for stale_marker in (_RCLONE_CFG_DIR / "rc_addr", _RCLONE_CFG_DIR / "mount_point"):
        try:
            stale_marker.unlink(missing_ok=True)
        except OSError:
            pass

def _pick_free_port(start_port: int = 5572) -> int:
    for port in range(start_port, start_port + 64):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
    return start_port

def _ensure_rclone_and_fuse() -> str:
    if not _FUSE_DEV.exists():
        raise RuntimeError("no_dev_fuse")

    if not shutil.which("fusermount3") and not shutil.which("fusermount"):
        if os.environ.get("MAYA_SKIP_APT") != "1" and shutil.which("apt-get"):
            subprocess.run(["apt-get", "update", "-qq"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            res = subprocess.run(["apt-get", "install", "-y", "-qq", "fuse3"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            if res.returncode != 0:
                subprocess.run(["apt-get", "install", "-y", "-qq", "fuse"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    if not shutil.which("fusermount3") and not shutil.which("fusermount"):
        raise RuntimeError("missing_fusermount")

    existing = shutil.which("rclone")
    if existing:
        return existing

    # Prefer official static Linux binary zip (fast, modern VFS, stdlib zipfile only)
    try:
        req = urllib.request.Request(_RCLONE_ZIP_URL, headers={{"User-Agent": "colabd/0.2"}})
        with urllib.request.urlopen(req, timeout=60) as resp:
            zbytes = resp.read()
        with zipfile.ZipFile(io.BytesIO(zbytes)) as zf:
            bin_member = next((m for m in zf.namelist() if m.endswith("/rclone") or m == "rclone"), None)
            if bin_member:
                _RCLONE_INSTALL_PATH.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_bin = tempfile.mkstemp(prefix=".rclone.", dir=str(_RCLONE_INSTALL_PATH.parent))
                try:
                    with os.fdopen(fd, "wb") as out_fh:
                        out_fh.write(zf.read(bin_member))
                    os.chmod(tmp_bin, 0o755)
                    os.replace(tmp_bin, _RCLONE_INSTALL_PATH)
                    return str(_RCLONE_INSTALL_PATH)
                except BaseException:
                    try:
                        os.unlink(tmp_bin)
                    except OSError:
                        pass
                    raise
    except Exception:
        pass

    if os.environ.get("MAYA_SKIP_APT") != "1" and shutil.which("apt-get"):
        subprocess.run(["apt-get", "update", "-qq"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        subprocess.run(["apt-get", "install", "-y", "-qq", "rclone"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

    found = shutil.which("rclone")
    if found:
        return found
    raise RuntimeError("rclone_install_failed")

def _load_and_refresh_drive_token():
    cands = []
    env_adc = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    if env_adc:
        cands.append(Path(os.path.expanduser(env_adc)))
    vm_adc = os.environ.get("COLABD_VM_ADC_FILE", "/content/.config/application_default_credentials.json").strip()
    if vm_adc:
        cands.append(Path(os.path.expanduser(vm_adc)))
    cands.append(Path.home() / ".config" / "gcloud" / "application_default_credentials.json")

    seen = set()
    valid_raws = []
    for cand in cands:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        if not cand.is_file():
            continue
        try:
            parsed = json.loads(cand.read_text(encoding="utf-8"))
            ctype = str(parsed.get("type") or "").strip() if isinstance(parsed, dict) else ""
            if (
                isinstance(parsed, dict)
                and (not ctype or ctype == "authorized_user")
                and parsed.get("refresh_token")
                and parsed.get("client_id")
                and parsed.get("client_secret")
            ):
                valid_raws.append(parsed)
        except Exception:
            continue
    if not valid_raws:
        raise RuntimeError("missing_vm_adc")

    saw_quota_err = False
    last_err = None
    for raw in valid_raws:
        client_id = str(raw["client_id"]).strip()
        client_secret = str(raw["client_secret"]).strip()
        refresh_token = str(raw["refresh_token"]).strip()
        quota_project_id = (
            os.environ.get("COLABD_DRIVE_QUOTA_PROJECT", "").strip()
            or os.environ.get("GOOGLE_CLOUD_QUOTA_PROJECT", "").strip()
            or _DEFAULT_QUOTA_PROJECT
            or str(raw.get("quota_project_id") or "").strip()
        )
        token_uri = (
            os.environ.get("COLABD_TOKEN_URI", "").strip()
            or str(raw.get("token_uri") or "").strip()
            or _DEFAULT_TOKEN_URI
        )
        form = urllib.parse.urlencode(
            {{
                "grant_type": "refresh_token",
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "scope": _DRIVE_SCOPE,
            }}
        ).encode("utf-8")
        try:
            req = urllib.request.Request(
                token_uri,
                data=form,
                headers={{"Content-Type": "application/x-www-form-urlencoded"}},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                tok_data = json.loads(resp.read().decode("utf-8", errors="replace"))
            access_token = str(tok_data.get("access_token") or "").strip()
            if not access_token:
                last_err = RuntimeError("empty_access_token")
                continue
            granted = set(str(tok_data.get("scope") or "").split())
            if _DRIVE_SCOPE not in granted:
                ti_base = (os.environ.get("COLABD_TOKENINFO_URL") or _DEFAULT_TOKENINFO_URL).rstrip("?")
                qs = urllib.parse.urlencode({{"access_token": access_token}})
                with urllib.request.urlopen(f"{{ti_base}}?{{qs}}", timeout=10) as ti_resp:
                    ti = json.loads(ti_resp.read().decode("utf-8", errors="replace"))
                if _DRIVE_SCOPE not in set(str(ti.get("scope") or "").split()):
                    last_err = RuntimeError("missing_drive_scope")
                    continue

            if os.environ.get("COLABD_SKIP_DRIVE_API_PROBE") != "1":
                drv_base = (os.environ.get("COLABD_DRIVE_API_BASE") or _DEFAULT_DRIVE_API_BASE).rstrip("/")
                probe_hdrs = {{"Authorization": f"Bearer {{access_token}}", "User-Agent": "colabd/0.2"}}
                if quota_project_id:
                    probe_hdrs["X-Goog-User-Project"] = quota_project_id
                try:
                    with urllib.request.urlopen(urllib.request.Request(f"{{drv_base}}/about?fields=user", headers=probe_hdrs), timeout=10) as _pr:
                        pass
                except urllib.error.HTTPError as exc:
                    err_txt = ""
                    try:
                        err_txt = exc.read().decode("utf-8", errors="replace").lower()
                    except Exception:
                        pass
                    if exc.code == 403 and any(
                        m in err_txt for m in ("quota project", "has not been used in project", "accessnotconfigured", "service_disabled", "x-goog-user-project")
                    ):
                        saw_quota_err = True
                        last_err = RuntimeError("quota_project_required")
                        continue
                    last_err = RuntimeError(f"drive_api_http_{{exc.code}}")
                    continue

            expires_in = int(tok_data.get("expires_in") or 3500)
            expiry_dt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=max(60, expires_in - 60))
            expiry_str = expiry_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            return client_id, client_secret, refresh_token, access_token, expiry_str, quota_project_id
        except Exception as exc:
            last_err = exc
            continue

    if saw_quota_err:
        raise RuntimeError("quota_project_required")
    if last_err is not None:
        raise last_err
    raise RuntimeError("missing_vm_adc")

def _colabd_mount_drive():
    if _is_healthy_mount(_MOUNT_POINT):
        print("COLABD_RCLONE_MOUNT_OK already_mounted")
        return

    _cleanup_stale_mount(_MOUNT_POINT)
    rclone_bin = _ensure_rclone_and_fuse()
    client_id, client_secret, refresh_token, access_token, expiry_str, quota_project_id = _load_and_refresh_drive_token()

    _RCLONE_CFG_DIR.mkdir(parents=True, exist_ok=True)
    _RCLONE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(_RCLONE_CFG_DIR, 0o700)
        os.chmod(_RCLONE_CACHE_DIR, 0o700)
    except OSError:
        pass

    rclone_conf = _RCLONE_CFG_DIR / "rclone.conf"
    rclone_log = _RCLONE_CFG_DIR / "rclone.log"
    rclone_start_log = _RCLONE_CFG_DIR / "rclone_start.log"
    rc_addr_file = _RCLONE_CFG_DIR / "rc_addr"
    mp_marker_file = _RCLONE_CFG_DIR / "mount_point"

    token_blob = json.dumps(
        {{
            "access_token": access_token,
            "token_type": "Bearer",
            "refresh_token": refresh_token,
            "expiry": expiry_str,
        }},
        separators=(",", ":"),
    )
    conf_text = (
        "[colabd_gdrive]\\n"
        "type = drive\\n"
        "scope = drive\\n"
        f"client_id = {{client_id}}\\n"
        f"client_secret = {{client_secret}}\\n"
        f"token = {{token_blob}}\\n"
    )
    _write_private_text(rclone_conf, conf_text)

    created_mp = False
    if not _MOUNT_POINT.exists():
        _MOUNT_POINT.mkdir(parents=True, exist_ok=True)
        created_mp = True

    rc_port = _pick_free_port(5572)
    rc_addr = f"127.0.0.1:{{rc_port}}"

    cmd = [
        rclone_bin,
        "mount",
        "colabd_gdrive:",
        str(_MOUNT_POINT),
        "--config",
        str(rclone_conf),
        "--cache-dir",
        str(_RCLONE_CACHE_DIR),
        "--vfs-cache-mode",
        "writes",
        "--vfs-cache-max-size",
        "10G",
        "--vfs-cache-max-age",
        "10m",
        "--vfs-write-back",
        "5s",
        "--vfs-read-chunk-size",
        "64M",
        "--vfs-read-chunk-size-limit",
        "512M",
        "--buffer-size",
        "64M",
        "--dir-cache-time",
        "30s",
        "--poll-interval",
        "5s",
        "--rc",
        "--rc-addr",
        rc_addr,
        "--rc-no-auth",
        "--log-file",
        str(rclone_log),
        "--log-level",
        "NOTICE",
        "--daemon-wait",
        "45s",
        "--daemon",
    ]
    if quota_project_id:
        cmd.extend(["--header", f"X-Goog-User-Project: {{quota_project_id}}"])
    if sys.platform.startswith("linux") and _MOUNT_POINT.exists() and not os.path.ismount(str(_MOUNT_POINT)):
        try:
            if any(_MOUNT_POINT.iterdir()):
                cmd.append("--allow-non-empty")
        except OSError:
            pass

    # NEVER pass stdout=subprocess.PIPE with `rclone --daemon`! Any inherited pipe FD held by
    # the forked daemon child causes subprocess.run().communicate() to block until timeout and
    # risks SIGPIPE on ephemeral kernel shutdown. Always redirect to a regular 0600 log file!
    _write_private_text(rclone_start_log, "")
    with open(rclone_start_log, "w", encoding="utf-8") as start_fh:
        res = subprocess.run(
            cmd,
            start_new_session=True,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=start_fh,
            stderr=subprocess.STDOUT,
            timeout=90,
            check=False,
        )
    if res.returncode != 0:
        if created_mp:
            try:
                _MOUNT_POINT.rmdir()
            except OSError:
                pass
        start_txt = ""
        try:
            start_txt = rclone_start_log.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            pass
        err_out = start_txt.splitlines()[-3:] if start_txt else []
        if not err_out and rclone_log.is_file():
            try:
                err_out = rclone_log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-3:]
            except OSError:
                pass
        raise RuntimeError("rclone_mount_rc=" + str(res.returncode) + " " + " | ".join(err_out))

    deadline = time.time() + 30.0
    while time.time() < deadline:
        if _is_healthy_mount(_MOUNT_POINT):
            _write_private_text(rc_addr_file, rc_addr + "\\n")
            _write_private_text(mp_marker_file, str(_MOUNT_POINT) + "\\n")
            print("COLABD_RCLONE_MOUNT_OK mounted")
            return
        time.sleep(0.5)

    if created_mp and not os.path.ismount(str(_MOUNT_POINT)):
        try:
            _MOUNT_POINT.rmdir()
        except OSError:
            pass
    tail = ""
    if rclone_log.is_file():
        try:
            tail = " | ".join(rclone_log.read_text(encoding="utf-8", errors="replace").splitlines()[-5:])
        except OSError:
            pass
    raise RuntimeError("mount_timeout " + tail)

try:
    _colabd_mount_drive()
except Exception as _exc:
    print(f"COLABD_RCLONE_MOUNT_FAIL {{_exc}}")
"""


def extract_prompt_and_url(msg: Dict[str, Any]) -> Tuple[str, bool, Optional[str]]:
    """Extract clean prompt text, password flag, and first HTTPS URL from a Jupyter input_request."""
    content = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(content, dict):
        prompt_text = str(msg or "")
        is_password = False
    else:
        prompt_text = str(content.get("prompt") or "")
        is_password = bool(content.get("password", False))

    match = OAUTH_URL_RE.search(prompt_text)
    url = match.group(0).rstrip(".,);") if match else None
    return prompt_text, is_password, url


def _read_user_line(prompt_label: str, is_password: bool = False) -> str:
    """Read a line from the interactive terminal (/dev/tty), falling back to sys.stdin."""
    if is_password and sys.stdin.isatty():
        return getpass.getpass(prompt_label)

    sys.stdout.write(prompt_label)
    sys.stdout.flush()
    if os.environ.get("COLABD_VM_AUTH_USE_STDIN") != "1":
        try:
            with open("/dev/tty", "r", encoding="utf-8", errors="replace") as tty:
                line = tty.readline()
                if line == "":
                    raise EOFError("EOF on /dev/tty")
                return line.rstrip("\r\n")
        except (FileNotFoundError, OSError):
            pass

    line = sys.stdin.readline()
    if line == "":
        raise EOFError("EOF on stdin")
    return line.rstrip("\r\n")


def _try_open_browser(url: str) -> bool:
    if os.environ.get("COLABD_NO_OPEN_BROWSER") == "1":
        return False
    if os.environ.get("BROWSER") == "/usr/bin/false":
        return False
    try:
        from colab_cli.utils import open_url_in_browser  # type: ignore

        return bool(open_url_in_browser(url))
    except Exception:
        return False


def make_stdin_hook(
    wsclient: Any,
    kernel_client: Any = None,
    input_reader: Optional[Callable[[str, bool], str]] = None,
    browser_opener: Optional[Callable[[str], bool]] = None,
    state_flags: Optional[Dict[str, Any]] = None,
) -> Callable[[Dict[str, Any]], None]:
    """Create a Jupyter-protocol-compliant stdin_hook that sends `input_reply` back to the kernel."""
    reader = input_reader or _read_user_line
    opener = browser_opener or _try_open_browser
    flags = state_flags if state_flags is not None else {}

    def on_stdin_request(msg: Dict[str, Any]) -> None:
        prompt_text, is_password, url = extract_prompt_and_url(msg)
        flags["stdin_requests"] = int(flags.get("stdin_requests", 0)) + 1

        sys.stdout.write("\n")
        if url:
            sys.stdout.write("========================================================================\n")
            sys.stdout.write("[Google / Drive 远端授权] 请在浏览器打开下方链接并完成登录同意：\n\n")
            sys.stdout.write(f"  {url}\n\n")
            if opener(url):
                sys.stdout.write("(已尝试在默认浏览器打开上述链接；若未弹出请手动复制打开)\n")
            sys.stdout.write("完成同意后，请复制网页显示的验证码并粘贴到下方：\n")
            sys.stdout.write("========================================================================\n")
            input_label = "请输入浏览器验证码 (Ctrl+C 取消): "
        else:
            cleaned = prompt_text.strip()
            input_label = (cleaned + " ") if cleaned else "请输入远端内核请求的值: "
        sys.stdout.flush()

        try:
            raw_val = reader(input_label, is_password)
        except KeyboardInterrupt:
            flags["cancelled"] = True
            sys.stdout.write("\n[已取消] 正在中断远端内核的授权等待...\n")
            sys.stdout.flush()
            if kernel_client is not None:
                try:
                    kernel_client.interrupt()
                except Exception:
                    pass
            return
        except EOFError:
            flags["eof"] = True
            raw_val = ""

        value = raw_val.strip() if url else raw_val

        # Only send reply if kernel hasn't already finished or queued another stdin request
        stdin_ready = getattr(wsclient, "stdin_channel", None)
        shell_ready = getattr(wsclient, "shell_channel", None)
        if stdin_ready is not None and shell_ready is not None:
            if stdin_ready.msg_ready() or shell_ready.msg_ready():
                return

        parent_header = msg.get("header") if isinstance(msg, dict) else None
        reply = wsclient.session.msg("input_reply", {"value": value}, parent=parent_header)
        wsclient.stdin_channel.send(reply)
        flags["replies_sent"] = int(flags.get("replies_sent", 0)) + 1
        if url:
            sys.stdout.write("[已提交] 验证码已回传远端 Colab 内核，正在完成令牌交换...\n")
            sys.stdout.flush()

    return on_stdin_request


def execute_kernel_interactive(
    runtime: Any,
    code: str,
    allow_stdin: bool = True,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    quiet_stdout: bool = False,
    input_reader: Optional[Callable[[str, bool], str]] = None,
    browser_opener: Optional[Callable[[str], bool]] = None,
    store_history: bool = True,
) -> Tuple[bool, str, List[str], Dict[str, Any]]:
    """Run code via `kernel_client.execute_interactive` with proper stdin_hook & live output."""
    kc = runtime.kernel_client
    wsclient = kc._manager.client

    stdout_chunks: List[str] = []
    errors: List[str] = []
    flags: Dict[str, Any] = {}

    def on_output(msg: Dict[str, Any]) -> None:
        mtype = (msg.get("header") or {}).get("msg_type") or msg.get("msg_type")
        content = msg.get("content") or {}
        if mtype == "stream":
            name = content.get("name", "stdout")
            text = str(content.get("text") or "")
            if name == "stdout":
                stdout_chunks.append(text)
                if not quiet_stdout:
                    sys.stdout.write(text)
                    sys.stdout.flush()
            else:
                if not quiet_stdout:
                    sys.stderr.write(text)
                    sys.stderr.flush()
        elif mtype == "error":
            ename = content.get("ename", "Error")
            evalue = content.get("evalue", "")
            tb = content.get("traceback") or []
            err_txt = "".join(tb) if tb else f"{ename}: {evalue}"
            errors.append(err_txt)
            if not quiet_stdout:
                sys.stderr.write(err_txt + "\n")
                sys.stderr.flush()

    stdin_hook = (
        make_stdin_hook(
            wsclient,
            kernel_client=kc,
            input_reader=input_reader,
            browser_opener=browser_opener,
            state_flags=flags,
        )
        if allow_stdin
        else None
    )

    exec_kwargs: Dict[str, Any] = {
        "allow_stdin": allow_stdin,
        "timeout": timeout,
        "output_hook": on_output,
        "stdin_hook": stdin_hook,
    }
    if not store_history:
        try:
            sig = inspect.signature(kc.execute_interactive)
            if "store_history" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                exec_kwargs["store_history"] = False
        except (TypeError, ValueError):
            pass

    reply = kc.execute_interactive(code, **exec_kwargs)
    reply_content = (reply or {}).get("content") or {}
    status = reply_content.get("status", "ok")
    if status == "error" and not errors:
        ename = reply_content.get("ename", "Error")
        evalue = reply_content.get("evalue", "Unknown error")
        errors.append(f"{ename}: {evalue}")

    ok = (status == "ok") and not errors and not flags.get("cancelled")
    return ok, "".join(stdout_chunks), errors, flags


def _open_runtime(config_path: Optional[str], auth_mode: str, session_name: Optional[str]) -> Tuple[Any, Any, str]:
    from colab_cli.auth import AuthProvider  # type: ignore
    from colab_cli.common import state  # type: ignore
    from colab_cli.runtime import ColabRuntime  # type: ignore

    state.config_path = config_path or None
    state.auth_provider = AuthProvider.ADC if auth_mode == "adc" else AuthProvider.OAUTH2
    resolved_name = state.resolve_session(session_name)
    sess = state.get_session(resolved_name)
    # Never attach state.history here so credential operations cannot leak into unredacted history/*.jsonl!
    runtime = ColabRuntime(sess.url, sess.token, session_name=sess.name, history=None)
    return runtime, sess, resolved_name


def _stop_runtime_cleanly(runtime: Any) -> None:
    """Close ephemeral kernel client AND shut down its remote Jupyter kernel so none leak."""
    try:
        runtime.stop(shutdown_kernel=True)
    except TypeError:
        runtime.stop()


def _resolve_local_quota_project() -> str:
    return (
        _sanitize_quota_project(os.environ.get("COLABD_DRIVE_QUOTA_PROJECT", ""))
        or _sanitize_quota_project(os.environ.get("GOOGLE_CLOUD_QUOTA_PROJECT", ""))
    )


def _check_vm_drive_auth_status(runtime: Any, quota_project_id: Optional[str] = None) -> str:
    effective_qp = (
        _sanitize_quota_project(quota_project_id)
        if quota_project_id is not None
        else _resolve_local_quota_project()
    )
    ok, stdout_txt, _errors, _flags = execute_kernel_interactive(
        runtime,
        build_remote_check_code(quota_project_id=effective_qp),
        allow_stdin=False,
        timeout=30.0,
        quiet_stdout=True,
        store_history=False,
    )
    if ok and "COLABD_VM_DRIVE_AUTH_OK" in stdout_txt:
        return "ok"
    if ok and "COLABD_VM_DRIVE_AUTH_QUOTA_PROJECT_REQUIRED" in stdout_txt:
        return "quota_project_required"
    return "missing"


def _check_vm_has_drive_auth(runtime: Any, quota_project_id: Optional[str] = None) -> bool:
    return _check_vm_drive_auth_status(runtime, quota_project_id=quota_project_id) == "ok"


def build_local_minimal_drive_adc(
    auth_mode: str,
    colab_config_dir: Optional[str] = None,
    adc_file: str = "",
) -> Tuple[Optional[Dict[str, str]], int, str]:
    """Load local credentials, strip downgraded fields, and pre-verify full Drive scope & API access.

    Returns `(minimal_adc_or_None, exit_code, detail_message)`.
    """
    cfg_dir = colab_config_dir or os.environ.get("COLAB_CLI_CONFIG_DIR", "~/.config/colab-cli")
    minimal = account_store.load_active_minimal_adc(auth_mode, cfg_dir, adc_file=adc_file)
    if not minimal:
        return (
            None,
            EXIT_LOCAL_CREDS_UNAVAILABLE,
            "未找到可用的本地 authorized_user 凭证 (需含 client_id / client_secret / refresh_token)",
        )

    status, _tok, _exp, detail = account_store.verify_minimal_adc_drive_ready(minimal)
    if status == "ok":
        return minimal, EXIT_OK, "ok"
    if status == "missing_scope":
        return None, EXIT_LOCAL_DRIVE_SCOPE_MISSING, detail
    if status == "quota_project_required":
        return None, EXIT_DRIVE_QUOTA_PROJECT_REQUIRED, detail
    return None, EXIT_ERROR, detail


def provision_adc_to_vm(
    runtime: Any,
    sess: Any,
    minimal_adc: Dict[str, str],
    contents_client: Any = None,
) -> Tuple[bool, str]:
    """Silently provision minimal authorized_user ADC credentials to the remote VM.

    Primary delivery uses Jupyter's Contents API (`ContentsClient.upload`) to a randomized
    staging file followed by a secret-free `store_history=False` install snippet that sets
    0600 permissions and deletes the staging file, ensuring ZERO secret bytes enter
    `colab-cli/history/*.jsonl` or IPython `history.sqlite`.
    """
    uploaded_via_contents = False
    stage_name = f".colabd_adc_stage_{secrets.token_hex(12)}.json"
    stage_rel = f"content/{stage_name}"
    stage_abs = f"/content/{stage_name}"

    client = contents_client
    if client is None and sess is not None:
        try:
            from colab_cli.contents import ContentsClient  # type: ignore

            client = ContentsClient(sess)
        except Exception:
            client = None

    if client is not None:
        fd, tmp_local = tempfile.mkstemp(prefix=".colabd_adc_up_")
        try:
            os.chmod(tmp_local, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(minimal_adc, fh)
                fh.flush()
            client.upload(tmp_local, stage_rel)
            uploaded_via_contents = True
        except Exception:
            uploaded_via_contents = False
        finally:
            try:
                os.unlink(tmp_local)
            except OSError:
                pass

    if uploaded_via_contents:
        code = _build_remote_install_from_stage_code(stage_abs, stage_rel)
    else:
        code = _build_remote_install_inline_code(minimal_adc)

    installed_ok = False
    try:
        ok, out_txt, errors, _flags = execute_kernel_interactive(
            runtime,
            code,
            allow_stdin=False,
            timeout=30.0,
            quiet_stdout=True,
            store_history=False,
        )
        installed_ok = bool(ok and "COLABD_ADC_PROVISIONED_OK" in out_txt)
    finally:
        # Ensure plaintext refresh_token staging file is NEVER left behind on the VM if remote install failed!
        if uploaded_via_contents and not installed_ok and client is not None and hasattr(client, "rm"):
            try:
                client.rm(stage_rel)
            except Exception:
                pass

    if not installed_ok:
        err_msg = errors[-1].splitlines()[-1] if errors else "远端写入 ADC 凭证文件失败"
        return False, err_msg

    vm_status = _check_vm_drive_auth_status(
        runtime,
        quota_project_id=_sanitize_quota_project(minimal_adc.get("quota_project_id")) or None,
    )
    if vm_status == "quota_project_required":
        return False, "远端 ADC 已写入，但 drive.googleapis.com 返回 HTTP 403 需要有效的 GCP Quota Project (DRIVE_QUOTA_PROJECT)"
    if vm_status != "ok":
        return False, "远端 ADC 已写入，但 Drive 权限域/API 核验未通过"
    return True, "contents" if uploaded_via_contents else "kernel_nohistory"


def _try_silent_provision(
    runtime: Any,
    sess: Any,
    auth_mode: str,
    adc_file: str = "",
    contents_client: Any = None,
) -> Tuple[int, str]:
    minimal, rc, detail = build_local_minimal_drive_adc(auth_mode, adc_file=adc_file)
    if rc != EXIT_OK or minimal is None:
        return rc, detail
    ok, method_or_err = provision_adc_to_vm(runtime, sess, minimal, contents_client=contents_client)
    if not ok:
        return EXIT_ERROR, method_or_err
    return EXIT_OK, method_or_err


def cmd_check(args: argparse.Namespace) -> int:
    runtime, _sess, _name = _open_runtime(args.config, args.auth, args.session)
    try:
        st = _check_vm_drive_auth_status(runtime)
        if st == "ok":
            print("COLABD_VM_DRIVE_AUTH_OK")
            return EXIT_OK
        if st == "quota_project_required":
            print("COLABD_VM_DRIVE_AUTH_QUOTA_PROJECT_REQUIRED")
            return EXIT_DRIVE_QUOTA_PROJECT_REQUIRED
        print("COLABD_VM_DRIVE_AUTH_MISSING")
        return EXIT_ERROR
    finally:
        _stop_runtime_cleanly(runtime)


def cmd_provision(args: argparse.Namespace) -> int:
    runtime, sess, name = _open_runtime(args.config, args.auth, args.session)
    try:
        if not args.force:
            try:
                if _check_vm_has_drive_auth(runtime):
                    if not args.quiet:
                        print(f"[colabd] 远端实例 '{name}' 已具备有效完整 Drive 权限凭证，跳过重复注入。")
                    return EXIT_OK
            except Exception:
                pass

        rc, detail = _try_silent_provision(runtime, sess, args.auth)
        if rc == EXIT_OK:
            if not args.quiet:
                print(f"[colabd] 已为远端实例 '{name}' 静默注入 Google Drive 凭证 (方式: {detail}) 并核验通过！")
            return EXIT_OK
        if not args.quiet:
            print(f"[colabd] 无法静默注入远端 Drive 凭证: {detail}", file=sys.stderr)
        return rc
    finally:
        _stop_runtime_cleanly(runtime)


def cmd_auth(args: argparse.Namespace) -> int:
    runtime, sess, name = _open_runtime(args.config, args.auth, args.session)
    try:
        if not args.force:
            try:
                if _check_vm_has_drive_auth(runtime):
                    print(f"[colabd] 远端实例 '{name}' 已具备有效 Google / Drive API 凭证，跳过重复授权。")
                    return EXIT_OK
            except Exception:
                pass

        if not args.interactive:
            rc, detail = _try_silent_provision(runtime, sess, args.auth)
            if rc == EXIT_OK:
                print(f"[colabd] 已从本地单次登录凭证静默注入远端实例 '{name}' 的 Google / Drive 权限 (0 交互)！")
                return EXIT_OK
            if rc == EXIT_LOCAL_DRIVE_SCOPE_MISSING:
                print(
                    "[colabd] 提示: 本地账号未包含完整 Google Drive 权限域 (drive)，无法静默注入。\n"
                    "         默认 Cloud SDK 客户端 (764086051850) 受 Google 安全策略限制无法申请完整 drive 权限；\n"
                    "         如需开新机云盘免验证，请将自建 Desktop OAuth 客户端 JSON 放至 ~/.colab-cli-oauth-config.json 后执行 'colabd auth refresh'。",
                    file=sys.stderr,
                )
                if args.no_interactive:
                    return rc
            elif rc == EXIT_DRIVE_QUOTA_PROJECT_REQUIRED:
                print(
                    f"[colabd] 提示: {detail}",
                    file=sys.stderr,
                )
                if args.no_interactive:
                    return rc
            elif args.no_interactive:
                print(f"[colabd] 静默注入失败: {detail}", file=sys.stderr)
                return rc

        print(f"[colabd] 正在为远端实例 '{name}' 启动交互式 Google / Drive 授权回调...")
        ok, _out, errors, flags = execute_kernel_interactive(
            runtime,
            REMOTE_AUTH_CODE,
            allow_stdin=True,
            timeout=args.timeout,
            quiet_stdout=False,
            store_history=False,
        )
        if flags.get("cancelled"):
            return 130
        if not ok:
            if errors:
                print(f"[colabd] 远端授权执行失败: {errors[-1].splitlines()[-1]}", file=sys.stderr)
            return EXIT_ERROR

        st = _check_vm_drive_auth_status(runtime)
        if st == "ok":
            print(f"[colabd] 远端实例 '{name}' Google / Drive API 凭证已生效并核验通过！")
            return EXIT_OK
        if st == "quota_project_required":
            print(
                "[colabd] 远端授权已完成，但 drive.googleapis.com 要求提供已启用 Drive API 的 GCP Quota Project "
                "(请在设置 [12]->[6] 配置 DRIVE_QUOTA_PROJECT)。",
                file=sys.stderr,
            )
            return EXIT_DRIVE_QUOTA_PROJECT_REQUIRED

        print(
            "[colabd] 远端授权命令已返回，但未检测到有效完整 Drive 作用域凭证（可能验证码无效或未勾选 Drive 权限）。",
            file=sys.stderr,
        )
        return EXIT_ERROR
    finally:
        _stop_runtime_cleanly(runtime)


def cmd_mount_drive(args: argparse.Namespace) -> int:
    runtime, sess, name = _open_runtime(args.config, args.auth, args.session)
    try:
        local_qp = _resolve_local_quota_project()
        # Ensure VM has verified full-Drive credentials first (silently from local single login!)
        vm_has_auth = False
        try:
            vm_has_auth = _check_vm_has_drive_auth(runtime, quota_project_id=local_qp)
        except Exception:
            vm_has_auth = False

        if not vm_has_auth:
            rc, detail = _try_silent_provision(runtime, sess, args.auth)
            if rc != EXIT_OK:
                print(f"[colabd] 无法静默准备远端 Drive 凭证 ({detail})", file=sys.stderr)
                return rc

        mount_code = build_remote_rclone_mount_code(
            mount_point=args.mount_point,
            quota_project_id=local_qp,
        )
        ok, out_txt, errors, _flags = execute_kernel_interactive(
            runtime,
            mount_code,
            allow_stdin=False,
            timeout=args.timeout,
            quiet_stdout=True,
            store_history=False,
        )
        if ok and "COLABD_RCLONE_MOUNT_OK" in out_txt:
            if not args.quiet:
                tag = "复用已有挂载" if "already_mounted" in out_txt else "rclone 静默挂载完成"
                print(f"[colabd] 远端实例 '{name}' Google Drive ({args.mount_point}) {tag}！")
            return EXIT_OK

        fail_line = ""
        for line in out_txt.splitlines():
            if "COLABD_RCLONE_MOUNT_FAIL" in line:
                fail_line = line.strip()
        if not fail_line and errors:
            fail_line = errors[-1].splitlines()[-1]
        print(f"[colabd] 远端 rclone 挂载 Google Drive 失败: {fail_line or '未知错误'}", file=sys.stderr)
        if "quota_project_required" in fail_line:
            return EXIT_DRIVE_QUOTA_PROJECT_REQUIRED
        return EXIT_ERROR
    finally:
        _stop_runtime_cleanly(runtime)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="colabd remote VM Google/Drive silent provisioning, interactive OAuth, and rclone mount helper"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    for cname, fn in (
        ("check", cmd_check),
        ("provision", cmd_provision),
        ("auth", cmd_auth),
        ("mount-drive", cmd_mount_drive),
    ):
        p = sub.add_parser(cname)
        p.add_argument("--config", default=None, help="Path to isolated sessions.json")
        p.add_argument("--auth", default="oauth2", choices=["oauth2", "adc"])
        p.add_argument("-s", "--session", default=None, help="Colab session name")
        if cname == "provision":
            p.add_argument("--force", action="store_true", help="Re-provision even if VM already has Drive creds")
            p.add_argument("--quiet", action="store_true")
        elif cname == "auth":
            p.add_argument("--force", action="store_true", help="Force re-auth even if VM already has credentials")
            p.add_argument("--interactive", action="store_true", help="Skip silent provisioning and run interactive browser flow")
            p.add_argument("--no-interactive", action="store_true", help="Fail instead of falling back to interactive browser flow")
            p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SEC)
        elif cname == "mount-drive":
            p.add_argument("--mount-point", default="/content/drive/MyDrive")
            p.add_argument("--timeout", type=float, default=DEFAULT_MOUNT_TIMEOUT_SEC)
            p.add_argument("--quiet", action="store_true")
        p.set_defaults(func=fn)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_ERROR
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"[colabd] 远端 VM 授权流程异常: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
