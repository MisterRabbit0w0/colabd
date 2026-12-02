#!/usr/bin/env python3
"""
Unit tests for colab_vm_auth.py (fixing google-colab-cli v0.8.0's broken `colab auth` stdin_hook)
and remote_supervisor.py's HTTP 401 token auto-refresh during Drive API streaming uploads.
"""

from __future__ import annotations

import argparse
import contextlib
import http.server
import io
import json
import os
import pathlib
import re
import socketserver
import stat
import sys
import tempfile
import threading
import time
import types
import urllib.parse
import urllib.request
import webbrowser

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "lib"))

import account_store  # noqa: E402
import colab_vm_auth  # noqa: E402


class FakeSession:
    def msg(self, msg_type: str, content: dict, parent=None) -> dict:
        return {
            "header": {"msg_id": "reply-1", "msg_type": msg_type},
            "parent_header": parent if isinstance(parent, dict) else {},
            "metadata": {},
            "content": content,
        }


class FakeChannel:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    def msg_ready(self) -> bool:
        return False

    def send(self, msg: dict) -> None:
        self.sent.append(msg)


class FakeWSClient:
    def __init__(self) -> None:
        self.session = FakeSession()
        self.stdin_channel = FakeChannel()
        self.shell_channel = FakeChannel()


class FakeManager:
    def __init__(self, wsclient: FakeWSClient) -> None:
        self.client = wsclient


class FakeKernelClient:
    def __init__(self, wsclient: FakeWSClient, input_request_msg: dict, cancel_mode: bool = False) -> None:
        self._manager = FakeManager(wsclient)
        self.input_request_msg = input_request_msg
        self.cancel_mode = cancel_mode
        self.interrupted = False

    def interrupt(self) -> None:
        self.interrupted = True

    def execute_interactive(self, code, allow_stdin=False, timeout=None, output_hook=None, stdin_hook=None):
        assert allow_stdin is True
        assert stdin_hook is not None
        stdin_hook(self.input_request_msg)
        if self.cancel_mode:
            return {"content": {"status": "error", "ename": "KeyboardInterrupt", "evalue": ""}}
        if output_hook:
            output_hook(
                {
                    "header": {"msg_type": "stream"},
                    "content": {"name": "stdout", "text": "Authenticated successfully.\n"},
                }
            )
        return {"content": {"status": "ok"}}


class FakeRuntime:
    def __init__(self, kc: FakeKernelClient) -> None:
        self.kernel_client = kc


def test_input_request_url_and_reply() -> None:
    real_prompt = (
        "Go to the following link in your browser, and complete the sign-in prompts:\n\n"
        "    https://accounts.google.com/o/oauth2/auth?response_type=code&client_id=32555940559.apps.googleusercontent.com"
        "&scope=openid+https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fdrive\n\n"
        "Once finished, enter the verification code provided in your browser: "
    )
    req_msg = {
        "header": {"msg_id": "req-744-13", "msg_type": "input_request"},
        "content": {"prompt": real_prompt, "password": False},
    }

    prompt_txt, is_pw, url = colab_vm_auth.extract_prompt_and_url(req_msg)
    assert is_pw is False
    assert url == (
        "https://accounts.google.com/o/oauth2/auth?response_type=code"
        "&client_id=32555940559.apps.googleusercontent.com"
        "&scope=openid+https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fdrive"
    )
    assert "Go to the following link" in prompt_txt

    ws = FakeWSClient()
    kc = FakeKernelClient(ws, req_msg)
    rt = FakeRuntime(kc)

    opened_urls: list[str] = []
    ok, out_txt, errors, flags = colab_vm_auth.execute_kernel_interactive(
        rt,
        colab_vm_auth.REMOTE_AUTH_CODE,
        allow_stdin=True,
        input_reader=lambda _lbl, _pw: "  4/0A-mock-verification-code  ",
        browser_opener=lambda u: (opened_urls.append(u) or True),
    )

    assert ok is True, f"Expected ok=True, got errors={errors}"
    assert "Authenticated successfully." in out_txt
    assert opened_urls == [url]
    assert flags.get("replies_sent") == 1
    assert len(ws.stdin_channel.sent) == 1
    sent_reply = ws.stdin_channel.sent[0]
    assert sent_reply["header"]["msg_type"] == "input_reply"
    assert sent_reply["parent_header"]["msg_id"] == "req-744-13"
    assert sent_reply["content"]["value"] == "4/0A-mock-verification-code"


def test_ctrl_c_interrupts_remote_kernel() -> None:
    req_msg = {
        "header": {"msg_id": "req-cancel", "msg_type": "input_request"},
        "content": {"prompt": "Visit https://accounts.google.com/o/oauth2/auth?x=1 and paste code: ", "password": False},
    }
    ws = FakeWSClient()
    kc = FakeKernelClient(ws, req_msg, cancel_mode=True)
    rt = FakeRuntime(kc)

    def raise_ctrl_c(_lbl: str, _pw: bool) -> str:
        raise KeyboardInterrupt()

    ok, _out, _errs, flags = colab_vm_auth.execute_kernel_interactive(
        rt,
        colab_vm_auth.REMOTE_AUTH_CODE,
        allow_stdin=True,
        input_reader=raise_ctrl_c,
        browser_opener=lambda _u: False,
    )
    assert ok is False
    assert flags.get("cancelled") is True
    assert kc.interrupted is True
    assert len(ws.stdin_channel.sent) == 0


def test_supervisor_401_token_refresh_mid_upload() -> None:
    """Verify remote_supervisor.stream_hf_to_drive_api auto-refreshes token on HTTP 401 mid-upload."""
    payload = (b"REFRESH_401_CHUNK_" * 60000)[: 1024 * 1024]  # 1 MiB (2 x 512 KiB chunks)

    with tempfile.TemporaryDirectory() as tmp:
        box = pathlib.Path(tmp)
        drive_dir = box / "drive"
        (drive_dir / "maya-models").mkdir(parents=True, exist_ok=True)
        work_dir = box / "work"
        work_dir.mkdir(parents=True, exist_ok=True)

        state = {
            "active_token": "tok-v1",
            "put_count": 0,
            "forced_401": False,
            "buf": bytearray(),
            "lock": threading.Lock(),
        }

        class RefreshHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _json(self, code, obj):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path.startswith("/org/repo/resolve/main/"):
                    rng = self.headers.get("Range")
                    if rng and rng.startswith("bytes="):
                        s_s, e_s = rng[6:].split("-", 1)
                        start = int(s_s) if s_s else 0
                        end = int(e_s) if e_s else len(payload) - 1
                        end = min(end, len(payload) - 1)
                        chunk = payload[start : end + 1]
                        self.send_response(206)
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                        self.send_header("Content-Length", str(len(chunk)))
                        self.end_headers()
                        self.wfile.write(chunk)
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if parsed.path == "/drive/v3/files":
                    self._json(200, {"files": []})
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                parsed = urllib.parse.urlparse(self.path)
                cl = int(self.headers.get("Content-Length") or "0")
                _ = self.rfile.read(cl) if cl else b""
                if parsed.path == "/drive/v3/files":
                    self._json(200, {"id": "fld-1", "name": "maya-models"})
                    return
                if parsed.path == "/upload/drive/v3/files":
                    h, p = self.server.server_address
                    self.send_response(200)
                    self.send_header("Location", f"http://{h}:{p}/upload/sess/1")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(404)
                self.end_headers()

            def do_PUT(self):
                cl = int(self.headers.get("Content-Length") or "0")
                chunk = self.rfile.read(cl) if cl else b""
                cr = self.headers.get("Content-Range", "")
                auth_hdr = self.headers.get("Authorization", "")

                with state["lock"]:
                    # Simulate token expiring right on the 2nd chunk!
                    if cr.startswith("bytes */"):
                        if auth_hdr != f"Bearer {state['active_token']}":
                            self.send_response(401)
                            self.end_headers()
                            return
                        self.send_response(308)
                        if len(state["buf"]) > 0:
                            self.send_header("Range", f"bytes=0-{len(state['buf']) - 1}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return

                    if state["put_count"] == 1 and not state["forced_401"]:
                        state["forced_401"] = True
                        state["active_token"] = "tok-v2"
                        self.send_response(401)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return

                    if auth_hdr != f"Bearer {state['active_token']}":
                        self.send_response(401)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return

                    m = re.match(r"bytes (\d+)-(\d+)/(\d+)", cr)
                    assert m, cr
                    start, end, total = int(m.group(1)), int(m.group(2)), int(m.group(3))
                    assert start == len(state["buf"])
                    state["buf"].extend(chunk)
                    state["put_count"] += 1
                    if len(state["buf"]) < total:
                        self.send_response(308)
                        self.send_header("Range", f"bytes=0-{end}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    out_p = drive_dir / "maya-models" / "refreshed.gguf"
                    out_p.write_bytes(bytes(state["buf"]))
                self._json(200, {"id": "f-1", "name": "refreshed.gguf", "size": str(len(payload))})

        class Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        srv = Srv(("127.0.0.1", 0), RefreshHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            old_env = dict(os.environ)
            os.environ["MAYA_WORK_ROOT"] = str(work_dir)
            os.environ["MAYA_DRIVE_MOUNT_ROOT"] = str(drive_dir)
            os.environ["COLABD_HF_BASE_URL"] = f"http://127.0.0.1:{port}"
            os.environ["COLABD_DRIVE_API_BASE"] = f"http://127.0.0.1:{port}/drive/v3"
            os.environ["COLABD_DRIVE_UPLOAD_BASE"] = f"http://127.0.0.1:{port}/upload/drive/v3"
            os.environ["COLABD_DRIVE_CHUNK_BYTES"] = str(512 * 1024)
            os.environ["COLABD_DISABLE_GCLOUD_TOKEN_FALLBACK"] = "1"
            os.environ.pop("COLABD_DRIVE_ACCESS_TOKEN", None)

            ns: dict = {"__name__": "test_refresh_401"}
            sup_src = (ROOT_DIR / "lib" / "remote_supervisor.py").read_text(encoding="utf-8")
            exec(compile(sup_src, "remote_supervisor.py", "exec"), ns)

            refreshes = {"n": 0}

            def fake_get_token(force_refresh: bool = False):
                if force_refresh:
                    refreshes["n"] += 1
                    return "tok-v2"
                return "tok-v1"

            ns["_get_drive_api_token"] = fake_get_token
            dst = drive_dir / "maya-models" / "refreshed.gguf"
            res = ns["stream_hf_to_drive_api"]("org/repo", "refreshed.gguf", dst, token="tok-v1")
            assert res == dst
            assert refreshes["n"] == 1, f"Expected exactly 1 token refresh on 401, got {refreshes['n']}"
            assert dst.read_bytes() == payload
        finally:
            os.environ.clear()
            os.environ.update(old_env)
            srv.shutdown()
            srv.server_close()


def _start_mock_oauth_server():
    """Start a local mock Google OAuth2 /token + /tokeninfo + /drive/v3/about + rclone RC server."""
    token_grants = {
        "rt-full-7": {
            "email": "full@example.com",
            "scopes": list(account_store.OAUTH2_FULL_SCOPES),
        },
        "rt-only-6": {
            "email": "six@example.com",
            "scopes": list(account_store.OAUTH2_PUBLIC_SCOPES),
        },
        "rt-no-cloud": {
            "email": "nocloud@example.com",
            "scopes": [
                account_store.SCOPE_OPENID,
                account_store.SCOPE_PROFILE,
                account_store.SCOPE_EMAIL,
                account_store.SCOPE_COLAB,
                account_store.SCOPE_DRIVE_FILE,
            ],
        },
        "rt-no-drive-file": {
            "email": "nodf@example.com",
            "scopes": [
                account_store.SCOPE_OPENID,
                account_store.SCOPE_PROFILE,
                account_store.SCOPE_EMAIL,
                account_store.SCOPE_CLOUD,
                account_store.SCOPE_COLAB,
            ],
        },
    }
    issued: dict[str, dict] = {
        "tok-cloud-only": {
            "email": "cloud@example.com",
            "scopes": [account_store.SCOPE_CLOUD],
            "client_id": "custom-cid",
        },
        "tok-drive-file-only": {
            "email": "df@example.com",
            "scopes": [account_store.SCOPE_DRIVE_FILE],
            "client_id": "custom-cid",
        },
    }
    rc_calls: list[dict] = []
    vfs_known_dirs: set[str] = {""}
    counter = {"n": 0}
    lock = threading.Lock()

    class OAuthHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _json(self, code: int, obj: dict) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            cl = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(cl).decode("utf-8", errors="replace") if cl else ""
            if self.path == "/vfs/refresh":
                parsed_body = json.loads(body or "{}")
                target_dir = str(parsed_body.get("dir") or "").strip("/")
                with lock:
                    rc_calls.append({"path": self.path, "body": parsed_body})
                    if target_dir in vfs_known_dirs:
                        # Refreshing a known dir reveals its direct child in our simulated newly-created tree
                        if target_dir == "":
                            vfs_known_dirs.add("maya-models")
                        elif target_dir == "maya-models":
                            vfs_known_dirs.add("maya-models/Mix-128G")
                        elif target_dir == "maya-models/Mix-128G":
                            vfs_known_dirs.add("maya-models/Mix-128G/sub")
                        res_obj = {"result": {target_dir: "OK"}}
                    else:
                        res_obj = {"result": {target_dir: "file does not exist"}}
                self._json(200, res_obj)
                return
            if self.path == "/vfs/stats":
                with lock:
                    rc_calls.append({"path": self.path, "body": json.loads(body or "{}")})
                self._json(200, {"diskCache": {"uploadsInProgress": 0, "uploadsQueued": 0}})
                return
            if self.path != "/token":
                self._json(404, {"error": "not_found"})
                return

            params = urllib.parse.parse_qs(body)
            rt = (params.get("refresh_token") or [""])[0]
            cid = (params.get("client_id") or [""])[0]
            req_scope_str = (params.get("scope") or [""])[0].strip()
            req_scopes = [s for s in req_scope_str.split() if s] if req_scope_str else []

            grant = token_grants.get(rt)
            if not grant:
                self._json(400, {"error": "invalid_grant"})
                return
            granted_set = set(grant["scopes"])
            if req_scopes and not set(req_scopes).issubset(granted_set):
                self._json(400, {"error": "invalid_scope", "error_description": "Requested scope not granted"})
                return
            out_scopes = req_scopes if req_scopes else list(grant["scopes"])
            with lock:
                counter["n"] += 1
                tok = f"ya29.mock.{rt}.{counter['n']}"
                issued[tok] = {"email": grant["email"], "scopes": out_scopes, "client_id": cid}
            self._json(
                200,
                {
                    "access_token": tok,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": " ".join(out_scopes),
                },
            )

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/drive/v3/about":
                auth_hdr = self.headers.get("Authorization", "")
                tok = auth_hdr[7:].strip() if auth_hdr.startswith("Bearer ") else ""
                qp = (self.headers.get("X-Goog-User-Project") or "").strip()
                with lock:
                    info = issued.get(tok)
                    rc_calls.append({"path": parsed.path, "quota_project": qp, "tok": tok})
                if not info:
                    self._json(401, {"error": {"code": 401, "message": "Invalid Credentials"}})
                    return
                if account_store.SCOPE_DRIVE_FULL not in set(info["scopes"]):
                    self._json(403, {"error": {"code": 403, "message": "Insufficient Permission"}})
                    return
                # Mirror REAL Google Drive API v3 behavior: default Cloud SDK ADC client 764086051850
                # returns HTTP 403 unless a valid X-Goog-User-Project quota project header is provided!
                if info.get("client_id") == account_store.DEFAULT_CLOUD_SDK_ADC_CLIENT_ID and qp != "valid-gcp-proj":
                    self._json(
                        403,
                        {
                            "error": {
                                "code": 403,
                                "message": (
                                    "Your application is authenticating by using local Application Default Credentials. "
                                    "The drive.googleapis.com API requires a quota project, which is not set by default."
                                ),
                            }
                        },
                    )
                    return
                self._json(200, {"user": {"emailAddress": info["email"]}})
                return

            if parsed.path != "/tokeninfo":
                self._json(404, {"error": "not_found"})
                return
            qs = urllib.parse.parse_qs(parsed.query)
            tok = (qs.get("access_token") or [""])[0]
            with lock:
                info = issued.get(tok)
            if not info:
                self._json(400, {"error": "invalid_token"})
                return
            self._json(
                200,
                {
                    "email": info["email"],
                    "scope": " ".join(info["scopes"]),
                    "expires_in": "3599",
                },
            )

    class Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    srv = Srv(("127.0.0.1", 0), OAuthHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, rc_calls


def test_account_store_6_required_scopes_and_minimal_adc_stripping() -> None:
    assert account_store.REQUIRED_SCOPES["oauth2"] == list(account_store.OAUTH2_PUBLIC_SCOPES)
    assert len(account_store.REQUIRED_SCOPES["oauth2"]) == 6
    assert account_store.OPTIONAL_SCOPES["oauth2"] == []
    assert account_store.OPTIONAL_SCOPES["adc"] == [account_store.SCOPE_EMAIL]

    # Missing cloud-platform & drive.file MUST both be flagged as required (not optional)
    whoami_no_cloud = """Auth provider: oauth2
Email:         alice@example.com
Scopes:
  - openid
  - https://www.googleapis.com/auth/userinfo.profile
  - https://www.googleapis.com/auth/userinfo.email
  - https://www.googleapis.com/auth/colaboratory
"""
    parsed = account_store._parse_whoami_output(whoami_no_cloud, "oauth2")
    assert account_store.SCOPE_CLOUD in parsed["missing_req"]
    assert account_store.SCOPE_DRIVE_FILE in parsed["missing_req"]
    assert parsed["missing_opt"] == []

    # Short OIDC aliases `email` and `profile` satisfy userinfo.email and userinfo.profile
    whoami_aliases = """Auth provider: oauth2
Email:         short@example.com
Scopes:
  - openid
  - email
  - profile
  - https://www.googleapis.com/auth/cloud-platform
  - https://www.googleapis.com/auth/colaboratory
  - https://www.googleapis.com/auth/drive.file
"""
    # Default Cloud SDK client (expect_full_drive=False): 6 standard scopes are complete with 0 warnings!
    parsed_6 = account_store._parse_whoami_output(whoami_aliases, "oauth2")
    assert parsed_6["missing_req"] == []
    assert parsed_6["missing_opt"] == []

    # Custom Desktop OAuth client (expect_full_drive=True): flags missing full `drive` until granted!
    parsed_6_expect = account_store._parse_whoami_output(whoami_aliases, "oauth2", expect_full_drive=True)
    assert parsed_6_expect["missing_req"] == []
    assert parsed_6_expect["missing_opt"] == [account_store.SCOPE_DRIVE_FULL]

    parsed_7 = account_store._parse_whoami_output(
        whoami_aliases, "oauth2", extra_scopes=[account_store.SCOPE_DRIVE_FULL], expect_full_drive=True
    )
    assert parsed_7["missing_req"] == []
    assert parsed_7["missing_opt"] == []
    assert account_store.SCOPE_DRIVE_FULL in parsed_7["scopes"]

    # Minimal ADC stripping MUST drop downgraded token, expiry, scopes, and id_token,
    # while PRESERVING valid quota_project_id (required by drive.googleapis.com for 764086051850)!
    old_qp = os.environ.pop("COLABD_DRIVE_QUOTA_PROJECT", None)
    old_gqp = os.environ.pop("GOOGLE_CLOUD_QUOTA_PROJECT", None)
    try:
        bloated = {
            "type": "authorized_user",
            "client_id": "cid-1",
            "client_secret": "csec-1",
            "refresh_token": "rt-full-7",
            "token": "downgraded-6-scope-access-token",
            "access_token": "also-downgraded",
            "expiry": "2099-01-01T00:00:00Z",
            "scopes": list(account_store.OAUTH2_PUBLIC_SCOPES),
            "quota_project_id": "my-quota-proj",
            "id_token": "jwt",
        }
        minimal = account_store.build_minimal_authorized_user_dict(bloated)
        assert minimal == {
            "type": "authorized_user",
            "client_id": "cid-1",
            "client_secret": "csec-1",
            "refresh_token": "rt-full-7",
            "token_uri": account_store.DEFAULT_TOKEN_URI,
            "quota_project_id": "my-quota-proj",
        }
        bloated_no_qp = {k: v for k, v in bloated.items() if k != "quota_project_id"}
        minimal_no_qp = account_store.build_minimal_authorized_user_dict(bloated_no_qp)
        assert minimal_no_qp == {
            "type": "authorized_user",
            "client_id": "cid-1",
            "client_secret": "csec-1",
            "refresh_token": "rt-full-7",
            "token_uri": account_store.DEFAULT_TOKEN_URI,
        }
        os.environ["COLABD_DRIVE_QUOTA_PROJECT"] = "env-quota-proj"
        minimal_env_qp = account_store.build_minimal_authorized_user_dict(bloated_no_qp)
        assert minimal_env_qp and minimal_env_qp.get("quota_project_id") == "env-quota-proj"
    finally:
        if old_qp is not None:
            os.environ["COLABD_DRIVE_QUOTA_PROJECT"] = old_qp
        else:
            os.environ.pop("COLABD_DRIVE_QUOTA_PROJECT", None)
        if old_gqp is not None:
            os.environ["GOOGLE_CLOUD_QUOTA_PROJECT"] = old_gqp
    assert account_store.build_minimal_authorized_user_dict({"type": "service_account", "private_key": "k"}) is None


def test_oauth_direct_inspect_drive_scope_and_7scope_login() -> None:
    srv, _ = _start_mock_oauth_server()
    port = srv.server_address[1]
    old_env = dict(os.environ)
    try:
        os.environ["COLABD_TOKEN_URI"] = f"http://127.0.0.1:{port}/token"
        os.environ["COLABD_TOKENINFO_URL"] = f"http://127.0.0.1:{port}/tokeninfo"
        os.environ["COLABD_DRIVE_API_BASE"] = f"http://127.0.0.1:{port}/drive/v3"

        # 1. Unchecked cloud-platform: unscoped inspect succeeds and names exact missing scope
        adc_nocloud = {
            "type": "authorized_user",
            "client_id": "cid",
            "client_secret": "csec",
            "refresh_token": "rt-no-cloud",
            "token_uri": f"http://127.0.0.1:{port}/token",
        }
        info_nc = account_store.inspect_minimal_adc_identity_and_scopes(adc_nocloud, "oauth2")
        assert info_nc["email"] == "nocloud@example.com"
        assert info_nc["missing_req"] == [account_store.SCOPE_CLOUD]

        # 2. Only 6 PUBLIC_SCOPES (drive.file, NO full drive): drive scope check MUST return False
        adc_6 = {**adc_nocloud, "refresh_token": "rt-only-6"}
        has_d6, tok6, _ = account_store.check_minimal_adc_has_drive_scope(adc_6)
        assert has_d6 is False and tok6 is None

        # 2b. Default Cloud SDK ADC client 764086051850 WITH full drive scope but NO quota_project_id
        #     MUST be caught as quota_project_required (NOT a false positive)!
        adc_764_no_qp = {
            "type": "authorized_user",
            "client_id": account_store.DEFAULT_CLOUD_SDK_ADC_CLIENT_ID,
            "client_secret": "csec",
            "refresh_token": "rt-full-7",
            "token_uri": f"http://127.0.0.1:{port}/token",
        }
        st_no_qp, tok_no_qp, _, msg_no_qp = account_store.verify_minimal_adc_drive_ready(adc_764_no_qp)
        assert st_no_qp == "quota_project_required" and tok_no_qp is None, (st_no_qp, msg_no_qp)
        assert "DRIVE_QUOTA_PROJECT" in msg_no_qp

        # 2c. Same 764086051850 client WITH valid quota_project_id succeeds!
        adc_764_with_qp = {**adc_764_no_qp, "quota_project_id": "valid-gcp-proj"}
        st_qp, tok_qp, _, _ = account_store.verify_minimal_adc_drive_ready(adc_764_with_qp)
        assert st_qp == "ok" and tok_qp

        # 3. Full 7 scopes stored in keyring with downgraded 6-scope token/scopes: MUST still detect full drive!
        with tempfile.TemporaryDirectory() as tmp:
            box = pathlib.Path(tmp)
            kr_file = box / "kr.json"
            os.environ["COLABD_KEYRING_FILE"] = str(kr_file)
            kr_file.write_text(
                json.dumps(
                    {
                        "google-colab-cli": {
                            "oauth_token": json.dumps(
                                {
                                    "client_id": "cid",
                                    "client_secret": "csec",
                                    "refresh_token": "rt-full-7",
                                    "token": "downgraded-tok",
                                    "expiry": "2099-01-01T00:00:00Z",
                                    "scopes": list(account_store.OAUTH2_PUBLIC_SCOPES),
                                }
                            )
                        }
                    }
                ),
                encoding="utf-8",
            )
            loaded = account_store.load_active_minimal_adc("oauth2", str(box / "colab-cli"))
            assert loaded is not None and "scopes" not in loaded and "token" not in loaded
            has_d7, tok7, exp7 = account_store.check_minimal_adc_has_drive_scope(loaded)
            assert has_d7 is True and tok7 and exp7 == 3600
            info_7 = account_store.inspect_minimal_adc_identity_and_scopes(loaded, "oauth2")
            assert info_7["email"] == "full@example.com"
            assert info_7["missing_req"] == []
            assert info_7["missing_opt"] == []
            assert account_store.SCOPE_DRIVE_FULL in info_7["scopes"]

            # 4. _read_auth_code_from_user MUST write prompt to stderr (NOT stdout, which auth.sh redirects to /dev/null!)
            os.environ["COLABD_OAUTH_USE_STDIN"] = "1"
            old_stdin = sys.stdin
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            try:
                sys.stdin = io.StringIO("  4/0A-from-stdin \n")
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    got_code = account_store._read_auth_code_from_user("Enter the authorization code: ")
            finally:
                sys.stdin = old_stdin
                os.environ.pop("COLABD_OAUTH_USE_STDIN", None)
            assert got_code == "4/0A-from-stdin"
            assert out_buf.getvalue() == "", f"Prompt leaked to stdout: {out_buf.getvalue()!r}"
            assert "Enter the authorization code:" in err_buf.getvalue()

            # 5. run_oauth2_remote_login requests all 7 scopes and stores token JSON into keyring
            captured: dict = {}

            class FakeCreds:
                def to_json(self) -> str:
                    return json.dumps(
                        {
                            "client_id": "cid",
                            "client_secret": "csec",
                            "refresh_token": "rt-full-7",
                            "scopes": list(account_store.OAUTH2_FULL_SCOPES),
                        }
                    )

            class FakeFlow:
                def __init__(self, cfg, scopes):
                    captured["cfg"] = cfg
                    captured["scopes"] = list(scopes)
                    self.redirect_uri = None
                    self.credentials = FakeCreds()

                def authorization_url(self, **kwargs):
                    captured["auth_url_kwargs"] = kwargs
                    return "https://accounts.google.com/o/oauth2/auth?mock=1", "state"

                def fetch_token(self, code: str):
                    captured["code"] = code
                    captured["relax_during_fetch"] = os.environ.get("OAUTHLIB_RELAX_TOKEN_SCOPE")

                def run_local_server(self, **kwargs):
                    captured["local_server_kwargs"] = kwargs
                    captured["relax_during_local_server"] = os.environ.get("OAUTHLIB_RELAX_TOKEN_SCOPE")
                    # Mirror real google_auth_oauthlib.flow.InstalledAppFlow.run_local_server()
                    # which prints authorization_prompt_message to sys.stdout!
                    print(
                        "Please visit this URL to authorize this application: "
                        "https://accounts.google.com/o/oauth2/auth?custom_local=1"
                    )
                    return self.credentials

            kr_login = box / "kr_login.json"
            os.environ["COLABD_KEYRING_FILE"] = str(kr_login)
            os.environ.pop("OAUTHLIB_RELAX_TOKEN_SCOPE", None)
            os.environ.pop("COLABD_OAUTH_REQUEST_FULL_DRIVE", None)
            default_cfg = {
                "installed": {
                    "client_id": account_store.DEFAULT_CLOUD_SDK_ADC_CLIENT_ID,
                    "client_secret": "csec",
                }
            }
            # 5a. Default Cloud SDK client (764086051850) MUST request ONLY the 6 verified PUBLIC_SCOPES
            #     (NEVER restricted full `auth/drive` which triggers Google's "This app is blocked" / "此应用已被阻止"!)
            ok, store_kind = account_store.run_oauth2_remote_login(
                colab_config_dir=str(box / "colab-cli"),
                client_config=default_cfg,
                flow_factory=FakeFlow,
                input_reader=lambda _p: " 4/0A-test-code ",
                browser_opener=lambda _u: False,
                open_browser=False,
            )
            assert ok is True and store_kind == "keyring"
            assert captured["scopes"] == list(account_store.OAUTH2_PUBLIC_SCOPES)
            assert account_store.SCOPE_DRIVE_FULL not in captured["scopes"]
            assert captured["auth_url_kwargs"] == {"prompt": "consent", "token_usage": "remote"}
            assert captured["code"] == "4/0A-test-code"
            assert captured["relax_during_fetch"] == "1"
            assert "local_server_kwargs" not in captured
            assert "OAUTHLIB_RELAX_TOKEN_SCOPE" not in os.environ
            saved_kr = json.loads(kr_login.read_text(encoding="utf-8"))
            assert "rt-full-7" in saved_kr["google-colab-cli"]["oauth_token"]

            # 5b. Explicit COLABD_OAUTH_REQUEST_FULL_DRIVE=1 allows opting into 7 scopes on default client
            #     (e.g. Google Workspace admins who explicitly trusted 764086051850 in Admin Console).
            captured.clear()
            os.environ["COLABD_OAUTH_REQUEST_FULL_DRIVE"] = "1"
            try:
                ok_optin, _ = account_store.run_oauth2_remote_login(
                    colab_config_dir=str(box / "colab-cli"),
                    client_config=default_cfg,
                    flow_factory=FakeFlow,
                    input_reader=lambda _p: " 4/0A-optin-code ",
                    browser_opener=lambda _u: False,
                    open_browser=False,
                )
            finally:
                os.environ.pop("COLABD_OAUTH_REQUEST_FULL_DRIVE", None)
            assert ok_optin is True
            assert captured["scopes"] == list(account_store.OAUTH2_FULL_SCOPES)

            # 6. Custom Desktop OAuth client (redirect_uris: ["http://localhost"]) MUST automatically
            #    request all 7 OAUTH2_FULL_SCOPES (including full `drive`) and use run_local_server
            #    instead of forcing REMOTE_REDIRECT_URI (which would fail with redirect_uri_mismatch),
            #    AND MUST redirect run_local_server()'s stdout URL prompt to stderr so it is never swallowed!
            captured.clear()
            custom_cfg = {
                "installed": {
                    "client_id": "999999999-custom.apps.googleusercontent.com",
                    "client_secret": "custom-sec",
                    "redirect_uris": ["http://localhost"],
                }
            }
            ls_out = io.StringIO()
            ls_err = io.StringIO()
            with contextlib.redirect_stdout(ls_out), contextlib.redirect_stderr(ls_err):
                ok_custom, _ = account_store.run_oauth2_remote_login(
                    colab_config_dir=str(box / "colab-cli"),
                    client_config=custom_cfg,
                    flow_factory=FakeFlow,
                    open_browser=False,
                )
            assert ok_custom is True
            assert captured["scopes"] == list(account_store.OAUTH2_FULL_SCOPES)
            assert captured["local_server_kwargs"] == {"port": 0, "prompt": "consent", "open_browser": False}
            assert captured["relax_during_local_server"] == "1"
            assert "auth_url_kwargs" not in captured
            assert ls_out.getvalue() == "", f"run_local_server URL leaked to stdout: {ls_out.getvalue()!r}"
            assert "https://accounts.google.com/o/oauth2/auth?custom_local=1" in ls_err.getvalue()

            # 6a. COLABD_OAUTH_REQUEST_FULL_DRIVE=0 restricts even custom clients to 6 PUBLIC_SCOPES
            captured.clear()
            os.environ["COLABD_OAUTH_REQUEST_FULL_DRIVE"] = "0"
            try:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    ok_optout, _ = account_store.run_oauth2_remote_login(
                        colab_config_dir=str(box / "colab-cli"),
                        client_config=custom_cfg,
                        flow_factory=FakeFlow,
                        open_browser=False,
                    )
            finally:
                os.environ.pop("COLABD_OAUTH_REQUEST_FULL_DRIVE", None)
            assert ok_optout is True
            assert captured["scopes"] == list(account_store.OAUTH2_PUBLIC_SCOPES)

            # 6a-2. oauth-client-info & oauth-check-drive-scope --skip-default-client
            custom_cfg_file = box / "custom_oauth_client.json"
            custom_cfg_file.write_text(json.dumps(custom_cfg), encoding="utf-8")
            default_cfg_file = box / "default_oauth_client.json"
            default_cfg_file.write_text(json.dumps(default_cfg), encoding="utf-8")

            ci_parser = account_store.build_parser()
            ci_buf1 = io.StringIO()
            with contextlib.redirect_stdout(ci_buf1):
                assert account_store.cmd_oauth_client_info(
                    ci_parser.parse_args(["oauth-client-info", "--config-path", str(custom_cfg_file)])
                ) == 0
            assert ci_buf1.getvalue().rstrip("\r\n").split("\x1f") == ["custom", "1", str(custom_cfg_file)]

            ci_buf2 = io.StringIO()
            with contextlib.redirect_stdout(ci_buf2):
                assert account_store.cmd_oauth_client_info(
                    ci_parser.parse_args(["oauth-client-info", "--config-path", str(default_cfg_file)])
                ) == 0
            assert ci_buf2.getvalue().rstrip("\r\n").split("\x1f") == ["default", "0", ""]

            kr_skip = box / "kr_skip_default.json"
            kr_skip.write_text(
                json.dumps(
                    {
                        "google-colab-cli": {
                            "oauth_token": json.dumps(
                                {
                                    "client_id": account_store.DEFAULT_CLOUD_SDK_ADC_CLIENT_ID,
                                    "client_secret": "csec",
                                    "refresh_token": "rt-full-7",
                                }
                            )
                        }
                    }
                ),
                encoding="utf-8",
            )
            os.environ["COLABD_KEYRING_FILE"] = str(kr_skip)
            # Without --skip-default-client, checks actual refresh_token (returns 0 for rt-full-7)
            assert account_store.cmd_oauth_check_drive_scope(
                ci_parser.parse_args(["oauth-check-drive-scope", "--colab-config-dir", str(box / "colab-cli")])
            ) == 0
            # With --skip-default-client, avoids guaranteed-400 /token roundtrip on default 764086051850 client
            assert account_store.cmd_oauth_check_drive_scope(
                ci_parser.parse_args(
                    ["oauth-check-drive-scope", "--skip-default-client", "--colab-config-dir", str(box / "colab-cli")]
                )
            ) == 1
            os.environ["COLABD_KEYRING_FILE"] = str(kr_login)

            # 6b. COLABD_NO_OPEN_BROWSER=1 disables open_browser for run_local_server too, and URL still reaches stderr
            captured.clear()
            os.environ["COLABD_NO_OPEN_BROWSER"] = "1"
            ls_out2 = io.StringIO()
            ls_err2 = io.StringIO()
            try:
                with contextlib.redirect_stdout(ls_out2), contextlib.redirect_stderr(ls_err2):
                    ok_nob, _ = account_store.run_oauth2_remote_login(
                        colab_config_dir=str(box / "colab-cli"),
                        client_config=custom_cfg,
                        flow_factory=FakeFlow,
                        open_browser=True,
                    )
            finally:
                os.environ.pop("COLABD_NO_OPEN_BROWSER", None)
            assert ok_nob is True
            assert captured["local_server_kwargs"]["open_browser"] is False
            assert ls_out2.getvalue() == ""
            assert "https://accounts.google.com/o/oauth2/auth?custom_local=1" in ls_err2.getvalue()

            # 6b-2. Headless browser failure (webbrowser.Error raised before printing URL when open_browser=True)
            #       MUST fall back to open_browser=False, print & immediately flush the auth URL to sys.stderr!
            class TrackingErrStream(io.StringIO):
                def __init__(self) -> None:
                    super().__init__()
                    self.flush_count = 0

                def flush(self) -> None:
                    self.flush_count += 1
                    super().flush()

            class HeadlessFailThenFallbackFlow(FakeFlow):
                def __init__(self, cfg, scopes):
                    super().__init__(cfg, scopes)
                    self.attempts: list[bool] = []

                def run_local_server(self, **kwargs):
                    self.attempts.append(bool(kwargs.get("open_browser")))
                    captured["headless_attempts"] = list(self.attempts)
                    if kwargs.get("open_browser"):
                        raise webbrowser.Error("could not locate runnable browser")
                    print(
                        "Please visit this URL to authorize this application: "
                        "https://accounts.google.com/o/oauth2/auth?headless_fallback=1"
                    )
                    captured["flushes_right_after_print"] = track_err.flush_count
                    return self.credentials

            captured.clear()
            os.environ.pop("COLABD_NO_OPEN_BROWSER", None)
            os.environ.pop("BROWSER", None)
            orig_display = os.environ.get("DISPLAY")
            os.environ["DISPLAY"] = ":0"
            track_out = io.StringIO()
            track_err = TrackingErrStream()
            try:
                with contextlib.redirect_stdout(track_out), contextlib.redirect_stderr(track_err):
                    ok_hf, _ = account_store.run_oauth2_remote_login(
                        colab_config_dir=str(box / "colab-cli"),
                        client_config=custom_cfg,
                        flow_factory=HeadlessFailThenFallbackFlow,
                        open_browser=True,
                    )
            finally:
                if orig_display is None:
                    os.environ.pop("DISPLAY", None)
                else:
                    os.environ["DISPLAY"] = orig_display
            assert ok_hf is True
            assert captured["headless_attempts"] == [True, False], captured
            assert captured["flushes_right_after_print"] > 0, "Redirected run_local_server prompt was not flushed!"
            assert track_out.getvalue() == ""
            assert "https://accounts.google.com/o/oauth2/auth?headless_fallback=1" in track_err.getvalue()

            # 6b-3. BROWSER=/bin/false also disables open_browser cleanly
            captured.clear()
            os.environ["BROWSER"] = "/bin/false"
            try:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    ok_bf, _ = account_store.run_oauth2_remote_login(
                        colab_config_dir=str(box / "colab-cli"),
                        client_config=custom_cfg,
                        flow_factory=FakeFlow,
                        open_browser=True,
                    )
            finally:
                os.environ.pop("BROWSER", None)
            assert ok_bf is True
            assert captured["local_server_kwargs"]["open_browser"] is False

            # 6b-4. When real google_auth_oauthlib.flow.InstalledAppFlow is installed (e.g. managed venv),
            #       verify REAL run_local_server() with empty webbrowser._tryorder falls back from
            #       webbrowser.Error, prints the real Google OAuth URL to stderr (NOT stdout), and completes!
            try:
                from google_auth_oauthlib.flow import InstalledAppFlow as _RealFlow  # type: ignore
            except Exception:
                _RealFlow = None
            if _RealFlow is not None:
                real_custom_cfg = {
                    "installed": {
                        "client_id": "999999999-custom.apps.googleusercontent.com",
                        "client_secret": "custom-sec",
                        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                        "token_uri": f"http://127.0.0.1:{port}/token",
                        "redirect_uris": ["http://localhost"],
                    }
                }
                orig_tryorder = getattr(webbrowser, "_tryorder", None)
                orig_browsers = getattr(webbrowser, "_browsers", None)
                orig_fetch = _RealFlow.fetch_token
                url_ready = threading.Event()
                captured_real_url: list[str] = []

                class SniffingErrStream(io.StringIO):
                    def write(self, s: str) -> int:
                        n = super().write(s)
                        if "https://accounts.google.com/o/oauth2/auth" in self.getvalue():
                            m = re.search(r"https://accounts\.google\.com/o/oauth2/auth\S+", self.getvalue())
                            if m and not captured_real_url:
                                captured_real_url.append(m.group(0))
                                url_ready.set()
                        return n

                def trigger_local_callback() -> None:
                    if not url_ready.wait(timeout=5.0):
                        return
                    parsed = urllib.parse.urlparse(captured_real_url[0])
                    qs = urllib.parse.parse_qs(parsed.query)
                    redir = qs["redirect_uri"][0]
                    state_val = qs["state"][0]
                    cb_url = f"{redir}?state={urllib.parse.quote(state_val)}&code=4/0A-real-local-cb"
                    try:
                        with urllib.request.urlopen(cb_url, timeout=5) as _r:
                            _r.read()
                    except Exception:
                        pass

                def fake_real_fetch_token(self, **kw):
                    self.oauth2session.token = {"access_token": "tok-real-cb", "refresh_token": "rt-full-7"}
                    self._creds_override = FakeCreds()
                    return self.oauth2session.token

                orig_creds_prop = _RealFlow.credentials
                try:
                    webbrowser._tryorder = []
                    webbrowser._browsers = {}
                    _RealFlow.fetch_token = fake_real_fetch_token  # type: ignore[method-assign]
                    _RealFlow.credentials = property(lambda self: self._creds_override)  # type: ignore[assignment]
                    orig_disp2 = os.environ.get("DISPLAY")
                    os.environ["DISPLAY"] = ":0"
                    real_out = io.StringIO()
                    real_err = SniffingErrStream()
                    cb_thread = threading.Thread(target=trigger_local_callback, daemon=True)
                    cb_thread.start()
                    with contextlib.redirect_stdout(real_out), contextlib.redirect_stderr(real_err):
                        ok_real, _ = account_store.run_oauth2_remote_login(
                            colab_config_dir=str(box / "colab-cli"),
                            client_config=real_custom_cfg,
                            open_browser=True,
                        )
                    cb_thread.join(timeout=3.0)
                    assert ok_real is True, real_err.getvalue()
                    assert real_out.getvalue() == "", f"Real InstalledAppFlow URL leaked to stdout: {real_out.getvalue()!r}"
                    assert captured_real_url and "999999999-custom.apps.googleusercontent.com" in captured_real_url[0]
                    assert "无法自动打开默认浏览器" in real_err.getvalue()
                finally:
                    if orig_disp2 is None:
                        os.environ.pop("DISPLAY", None)
                    else:
                        os.environ["DISPLAY"] = orig_disp2
                    _RealFlow.fetch_token = orig_fetch  # type: ignore[method-assign]
                    _RealFlow.credentials = orig_creds_prop  # type: ignore[assignment]
                    webbrowser._tryorder = orig_tryorder
                    webbrowser._browsers = orig_browsers

            # 6c. cmd_oauth_login supports --quiet (suppressing only trailing storage kind on stdout, never stderr URL)
            parser = account_store.build_parser()
            q_args = parser.parse_args(["oauth-login", "--colab-config-dir", str(box / "colab-cli"), "--quiet"])
            assert q_args.quiet is True
            v_args = parser.parse_args(["oauth-login", "--colab-config-dir", str(box / "colab-cli")])
            assert v_args.quiet is False

            orig_run_login = account_store.run_oauth2_remote_login
            try:
                def stub_login(**_kw):
                    sys.stderr.write("https://accounts.google.com/o/oauth2/auth?cmd_quiet=1\n")
                    return True, "keyring"

                account_store.run_oauth2_remote_login = stub_login
                q_out, q_err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(q_out), contextlib.redirect_stderr(q_err):
                    assert account_store.cmd_oauth_login(q_args) == 0
                assert q_out.getvalue() == ""
                assert "https://accounts.google.com/o/oauth2/auth?cmd_quiet=1" in q_err.getvalue()

                v_out, v_err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(v_out), contextlib.redirect_stderr(v_err):
                    assert account_store.cmd_oauth_login(v_args) == 0
                assert v_out.getvalue().strip() == "keyring"
                assert "https://accounts.google.com/o/oauth2/auth?cmd_quiet=1" in v_err.getvalue()
            finally:
                account_store.run_oauth2_remote_login = orig_run_login
    finally:
        os.environ.clear()
        os.environ.update(old_env)
        srv.shutdown()
        srv.server_close()


def test_remote_check_code_and_supervisor_reject_non_drive_scope() -> None:
    srv, rc_calls = _start_mock_oauth_server()
    port = srv.server_address[1]
    old_env = dict(os.environ)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            box = pathlib.Path(tmp)
            fake_home = box / "home"
            fake_home.mkdir()
            adc_path = box / "vm_adc.json"

            os.environ["HOME"] = str(fake_home)
            os.environ["COLABD_VM_ADC_FILE"] = str(adc_path)
            os.environ["COLABD_TOKEN_URI"] = f"http://127.0.0.1:{port}/token"
            os.environ["COLABD_TOKENINFO_URL"] = f"http://127.0.0.1:{port}/tokeninfo"
            os.environ["COLABD_DRIVE_API_BASE"] = f"http://127.0.0.1:{port}/drive/v3"
            os.environ["COLABD_DISABLE_GCLOUD_TOKEN_FALLBACK"] = "1"
            os.environ.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
            os.environ.pop("COLABD_DRIVE_ACCESS_TOKEN", None)
            os.environ.pop("COLABD_DRIVE_QUOTA_PROJECT", None)
            os.environ.pop("GOOGLE_CLOUD_QUOTA_PROJECT", None)

            def run_remote_check() -> str:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    exec(compile(colab_vm_auth.REMOTE_CHECK_CODE, "REMOTE_CHECK_CODE", "exec"), {"__name__": "__main__"})
                return buf.getvalue()

            # Case 1: User ADC with ONLY 6 scopes (has drive.file + cloud-platform, NO full drive,
            # plus an unexpired cached token!) -> MUST NOT false-positive!
            adc_path.write_text(
                json.dumps(
                    {
                        "type": "authorized_user",
                        "client_id": "cid",
                        "client_secret": "csec",
                        "refresh_token": "rt-only-6",
                        "token": "tok-drive-file-only",
                        "expiry": "2099-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            t0 = time.monotonic()
            assert "COLABD_VM_DRIVE_AUTH_MISSING" in run_remote_check()
            # Must fail fast without 12s GCE metadata timeout!
            assert (time.monotonic() - t0) < 5.0, "REMOTE_CHECK_CODE stalled on GCE metadata!"

            # Verify remote_supervisor._get_drive_api_token() ALSO rejects it (no false positive!)
            sup_ns: dict = {"__name__": "test_scope_check"}
            sup_src = (ROOT_DIR / "lib" / "remote_supervisor.py").read_text(encoding="utf-8")
            exec(compile(sup_src, "remote_supervisor.py", "exec"), sup_ns)
            assert sup_ns["_get_drive_api_token"](force_refresh=True) is None

            # Case 1b: Default 764086051850 client WITH full drive scope but NO quota_project_id
            #          MUST be caught as QUOTA_PROJECT_REQUIRED (NOT OK!) and rejected by _get_drive_api_token()!
            adc_path.write_text(
                json.dumps(
                    {
                        "type": "authorized_user",
                        "client_id": account_store.DEFAULT_CLOUD_SDK_ADC_CLIENT_ID,
                        "client_secret": "csec",
                        "refresh_token": "rt-full-7",
                    }
                ),
                encoding="utf-8",
            )
            assert "COLABD_VM_DRIVE_AUTH_QUOTA_PROJECT_REQUIRED" in run_remote_check()
            assert sup_ns["_get_drive_api_token"](force_refresh=True) is None

            # Case 1c: Default 764086051850 client WITH quota_project_id='valid-gcp-proj' MUST pass
            #          and propagate X-Goog-User-Project to _drive_api_headers()!
            adc_path.write_text(
                json.dumps(
                    {
                        "type": "authorized_user",
                        "client_id": account_store.DEFAULT_CLOUD_SDK_ADC_CLIENT_ID,
                        "client_secret": "csec",
                        "refresh_token": "rt-full-7",
                        "quota_project_id": "valid-gcp-proj",
                    }
                ),
                encoding="utf-8",
            )
            assert "COLABD_VM_DRIVE_AUTH_OK" in run_remote_check()
            tok_qp = sup_ns["_get_drive_api_token"](force_refresh=True)
            assert tok_qp and tok_qp.startswith("ya29.mock.rt-full-7.")
            hdrs_qp = sup_ns["_drive_api_headers"](tok_qp)
            assert hdrs_qp.get("X-Goog-User-Project") == "valid-gcp-proj"
            assert any(c["path"] == "/drive/v3/about" and c["quota_project"] == "valid-gcp-proj" for c in rc_calls)

            # Verify google.auth.default() returning a user credential WITHOUT drive scope is ALSO rejected!
            adc_path.unlink()
            class FakeCloudOnlyCreds:
                valid = True
                token = "tok-cloud-only"
                granted_scopes = None

                def refresh(self, _req):
                    pass

            fake_ga = types.ModuleType("google.auth")
            fake_ga.default = lambda scopes=None: (FakeCloudOnlyCreds(), None)  # type: ignore[attr-defined]
            fake_ga_tr = types.ModuleType("google.auth.transport")
            fake_ga_req = types.ModuleType("google.auth.transport.requests")
            fake_ga_req.Request = object  # type: ignore[attr-defined]
            fake_google = sys.modules.get("google") or types.ModuleType("google")
            saved_mods = {
                k: sys.modules.get(k)
                for k in ("google", "google.auth", "google.auth.transport", "google.auth.transport.requests")
            }
            sys.modules["google"] = fake_google
            sys.modules["google.auth"] = fake_ga
            sys.modules["google.auth.transport"] = fake_ga_tr
            sys.modules["google.auth.transport.requests"] = fake_ga_req
            try:
                assert "COLABD_VM_DRIVE_AUTH_MISSING" in run_remote_check()
                assert sup_ns["_get_drive_api_token"](force_refresh=True) is None
            finally:
                for k, v in saved_mods.items():
                    if v is None:
                        sys.modules.pop(k, None)
                    else:
                        sys.modules[k] = v

            # Case 2: Custom client User ADC with full 7 scopes (even with downgraded scopes & stale token!) -> MUST succeed!
            adc_path.write_text(
                json.dumps(
                    {
                        "type": "authorized_user",
                        "client_id": "cid",
                        "client_secret": "csec",
                        "refresh_token": "rt-full-7",
                        "token": "tok-cloud-only",
                        "scopes": [account_store.SCOPE_DRIVE_FILE],
                        "expiry": "2099-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            assert "COLABD_VM_DRIVE_AUTH_OK" in run_remote_check()
            tok1 = sup_ns["_get_drive_api_token"](force_refresh=True)
            assert tok1 and tok1.startswith("ya29.mock.rt-full-7.")
            # Cached call returns same token; force_refresh mints a brand-new token
            assert sup_ns["_get_drive_api_token"]() == tok1
            tok2 = sup_ns["_get_drive_api_token"](force_refresh=True)
            assert tok2 and tok2 != tok1
    finally:
        os.environ.clear()
        os.environ.update(old_env)
        srv.shutdown()
        srv.server_close()


def test_silent_provision_contents_api_no_history_leak_and_kernel_shutdown() -> None:
    srv, _ = _start_mock_oauth_server()
    port = srv.server_address[1]
    old_env = dict(os.environ)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            box = pathlib.Path(tmp)
            fake_home = box / "home"
            content_dir = box / "content"
            fake_home.mkdir()
            content_dir.mkdir()
            vm_adc_file = content_dir / ".config" / "application_default_credentials.json"
            kr_file = box / "kr.json"

            os.environ["HOME"] = str(fake_home)
            os.environ["COLABD_VM_ADC_FILE"] = str(vm_adc_file)
            os.environ["COLABD_KEYRING_FILE"] = str(kr_file)
            os.environ["COLAB_CLI_CONFIG_DIR"] = str(box / "colab-cli")
            os.environ["COLABD_TOKEN_URI"] = f"http://127.0.0.1:{port}/token"
            os.environ["COLABD_TOKENINFO_URL"] = f"http://127.0.0.1:{port}/tokeninfo"
            os.environ["COLABD_DRIVE_API_BASE"] = f"http://127.0.0.1:{port}/drive/v3"
            os.environ["COLABD_DISABLE_GCLOUD_TOKEN_FALLBACK"] = "1"
            os.environ.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
            os.environ.pop("COLABD_DRIVE_QUOTA_PROJECT", None)
            os.environ.pop("GOOGLE_CLOUD_QUOTA_PROJECT", None)

            kr_file.write_text(
                json.dumps(
                    {
                        "google-colab-cli": {
                            "oauth_token": json.dumps(
                                {
                                    "client_id": "cid-secret-check",
                                    "client_secret": "SUPER_SECRET_CLIENT_VAL",
                                    "refresh_token": "rt-full-7",
                                    "token": "downgraded-tok",
                                    "scopes": list(account_store.OAUTH2_PUBLIC_SCOPES),
                                }
                            )
                        }
                    }
                ),
                encoding="utf-8",
            )

            class SandboxContentsClient:
                def __init__(self, fail: bool = False) -> None:
                    self.fail = fail
                    self.uploads: list[tuple[str, str]] = []
                    self.removed: list[str] = []

                def upload(self, local_path: str, remote_path: str) -> None:
                    if self.fail:
                        raise RuntimeError("simulated Contents API error")
                    assert remote_path.startswith("content/")
                    rel = remote_path[len("content/") :]
                    dst = content_dir / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(pathlib.Path(local_path).read_bytes())
                    self.uploads.append((local_path, remote_path))

                def rm(self, remote_path: str) -> None:
                    self.removed.append(remote_path)
                    if remote_path.startswith("content/"):
                        rel = remote_path[len("content/") :]
                        (content_dir / rel).unlink(missing_ok=True)

            class ExecSandboxKernelClient:
                def __init__(self, fail_exec: bool = False) -> None:
                    self._manager = FakeManager(FakeWSClient())
                    self.calls: list[dict] = []
                    self.fail_exec = fail_exec

                def execute_interactive(
                    self,
                    code: str,
                    allow_stdin: bool = False,
                    timeout: float | None = None,
                    output_hook=None,
                    stdin_hook=None,
                    store_history: bool = True,
                ):
                    self.calls.append({"code": code, "allow_stdin": allow_stdin, "store_history": store_history})
                    if self.fail_exec:
                        return {"content": {"status": "error", "ename": "RuntimeError", "evalue": "boom"}}
                    # Rewrite /content staging path to our sandbox content_dir
                    patched = code.replace("'/content/", f"'{content_dir}/")
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        exec(compile(patched, "sandbox_kernel", "exec"), {"__name__": "__main__"})
                    if output_hook:
                        output_hook(
                            {
                                "header": {"msg_type": "stream"},
                                "content": {"name": "stdout", "text": buf.getvalue()},
                            }
                        )
                    return {"content": {"status": "ok"}}

            class TrackedRuntime:
                def __init__(self, kc: ExecSandboxKernelClient) -> None:
                    self.kernel_client = kc
                    self.stop_calls: list[bool] = []

                def stop(self, shutdown_kernel: bool = False) -> None:
                    self.stop_calls.append(shutdown_kernel)

            # 1. Primary path: ContentsClient upload -> secret-free kernel code, 0600 files at both paths, staging deleted
            kc = ExecSandboxKernelClient()
            rt = TrackedRuntime(kc)
            cc = SandboxContentsClient(fail=False)
            minimal, rc, _ = colab_vm_auth.build_local_minimal_drive_adc("oauth2")
            assert rc == colab_vm_auth.EXIT_OK and minimal is not None
            ok, method = colab_vm_auth.provision_adc_to_vm(rt, object(), minimal, contents_client=cc)
            assert ok is True and method == "contents"
            assert len(cc.uploads) == 1
            for call in kc.calls:
                assert call["store_history"] is False, "Provisioning/check MUST pass store_history=False"
                assert "rt-full-7" not in call["code"], "refresh_token leaked into kernel execute code!"
                assert "SUPER_SECRET_CLIENT_VAL" not in call["code"], "client_secret leaked into kernel execute code!"
            gcloud_adc = fake_home / ".config" / "gcloud" / "application_default_credentials.json"
            assert vm_adc_file.is_file() and gcloud_adc.is_file()
            assert stat.S_IMODE(vm_adc_file.stat().st_mode) == 0o600
            assert stat.S_IMODE(gcloud_adc.stat().st_mode) == 0o600
            provisioned_data = json.loads(vm_adc_file.read_text(encoding="utf-8"))
            assert set(provisioned_data.keys()) == {"type", "client_id", "client_secret", "refresh_token", "token_uri"}
            assert not list(content_dir.glob(".colabd_adc_stage_*.json")), "Staging file was not deleted!"

            # 1b. If remote kernel install fails AFTER ContentsClient.upload, client.rm(stage_rel) MUST delete staging file!
            cc_fail_k = SandboxContentsClient(fail=False)
            rt_fail_k = TrackedRuntime(ExecSandboxKernelClient(fail_exec=True))
            ok_fk, _ = colab_vm_auth.provision_adc_to_vm(rt_fail_k, object(), minimal, contents_client=cc_fail_k)
            assert ok_fk is False
            assert len(cc_fail_k.removed) == 1, "Staging file was NOT cleaned up via ContentsClient.rm() on kernel failure!"
            assert not list(content_dir.glob(".colabd_adc_stage_*.json"))

            # 2. Fallback path when ContentsClient fails: still store_history=False and 0600 files created
            vm_adc_file.unlink()
            gcloud_adc.unlink()
            kc2 = ExecSandboxKernelClient()
            rt2 = TrackedRuntime(kc2)
            ok2, method2 = colab_vm_auth.provision_adc_to_vm(rt2, object(), minimal, contents_client=SandboxContentsClient(fail=True))
            assert ok2 is True and method2 == "kernel_nohistory"
            assert all(c["store_history"] is False for c in kc2.calls)
            assert vm_adc_file.is_file() and gcloud_adc.is_file()

            # 3. Verify cmd_check, cmd_provision, and cmd_auth ALWAYS call stop(shutdown_kernel=True),
            #    and cmd_auth runs silently (0 stdin prompts) when local creds have full drive!
            orig_open = colab_vm_auth._open_runtime
            try:
                # 3a. cmd_check shuts down ephemeral kernel
                rt_chk = TrackedRuntime(ExecSandboxKernelClient())
                colab_vm_auth._open_runtime = lambda _c, _a, _s: (rt_chk, None, "sess1")
                assert colab_vm_auth.cmd_check(argparse.Namespace(config=None, auth="oauth2", session="sess1")) == 0
                assert rt_chk.stop_calls == [True], f"Expected shutdown_kernel=True, got {rt_chk.stop_calls}"

                # 3b. cmd_auth silently provisions with ZERO stdin prompts when VM has no ADC yet
                vm_adc_file.unlink()
                gcloud_adc.unlink()
                kc_auth = ExecSandboxKernelClient()
                rt_auth = TrackedRuntime(kc_auth)
                colab_vm_auth._open_runtime = lambda _c, _a, _s: (rt_auth, None, "sess1")
                auth_rc = colab_vm_auth.cmd_auth(
                    argparse.Namespace(
                        config=None,
                        auth="oauth2",
                        session="sess1",
                        force=False,
                        interactive=False,
                        no_interactive=True,
                        timeout=30.0,
                    )
                )
                assert auth_rc == 0
                assert all(c["allow_stdin"] is False for c in kc_auth.calls), "Silent auth should never prompt stdin!"
                assert rt_auth.stop_calls == [True]

                # 3c. cmd_provision returns EXIT_LOCAL_DRIVE_SCOPE_MISSING (3) when local creds lack `drive`
                vm_adc_file.unlink()
                gcloud_adc.unlink()
                kr_file.write_text(
                    json.dumps(
                        {
                            "google-colab-cli": {
                                "oauth_token": json.dumps(
                                    {"client_id": "cid", "client_secret": "csec", "refresh_token": "rt-only-6"}
                                )
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                rt_p3 = TrackedRuntime(ExecSandboxKernelClient())
                colab_vm_auth._open_runtime = lambda _c, _a, _s: (rt_p3, None, "sess1")
                p3_rc = colab_vm_auth.cmd_provision(
                    argparse.Namespace(config=None, auth="oauth2", session="sess1", force=True, quiet=True)
                )
                assert p3_rc == colab_vm_auth.EXIT_LOCAL_DRIVE_SCOPE_MISSING
                assert rt_p3.stop_calls == [True]

                # 3d. cmd_mount_drive returns EXIT_LOCAL_DRIVE_SCOPE_MISSING and shuts down kernel when local lacks `drive`
                rt_m3 = TrackedRuntime(ExecSandboxKernelClient())
                colab_vm_auth._open_runtime = lambda _c, _a, _s: (rt_m3, None, "sess1")
                m3_rc = colab_vm_auth.cmd_mount_drive(
                    argparse.Namespace(
                        config=None,
                        auth="oauth2",
                        session="sess1",
                        mount_point="/content/drive/MyDrive",
                        timeout=30.0,
                        quiet=True,
                    )
                )
                assert m3_rc == colab_vm_auth.EXIT_LOCAL_DRIVE_SCOPE_MISSING
                assert rt_m3.stop_calls == [True]

                # 3e. Default 764086051850 client WITH drive scope but NO quota project returns EXIT_DRIVE_QUOTA_PROJECT_REQUIRED (5)
                kr_file.write_text(
                    json.dumps(
                        {
                            "google-colab-cli": {
                                "oauth_token": json.dumps(
                                    {
                                        "client_id": account_store.DEFAULT_CLOUD_SDK_ADC_CLIENT_ID,
                                        "client_secret": "csec",
                                        "refresh_token": "rt-full-7",
                                    }
                                )
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                rt_p5 = TrackedRuntime(ExecSandboxKernelClient())
                colab_vm_auth._open_runtime = lambda _c, _a, _s: (rt_p5, None, "sess1")
                p5_rc = colab_vm_auth.cmd_provision(
                    argparse.Namespace(config=None, auth="oauth2", session="sess1", force=True, quiet=True)
                )
                assert p5_rc == colab_vm_auth.EXIT_DRIVE_QUOTA_PROJECT_REQUIRED
                assert rt_p5.stop_calls == [True]
            finally:
                colab_vm_auth._open_runtime = orig_open
    finally:
        os.environ.clear()
        os.environ.update(old_env)
        srv.shutdown()
        srv.server_close()


def test_rclone_mount_code_and_supervisor_vfs_refresh() -> None:
    srv, rc_calls = _start_mock_oauth_server()
    port = srv.server_address[1]
    old_env = dict(os.environ)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            box = pathlib.Path(tmp)
            fake_home = box / "home"
            fake_bin = box / "bin"
            rc_cfg_dir = box / "rclone_cfg"
            rc_cache_dir = box / "rclone_cache"
            mp = box / "drive" / "MyDrive"
            fuse_dev = box / "fake_dev_fuse"
            mounted_flag = box / "rclone_mounted.flag"
            rclone_args_log = box / "rclone_args.txt"
            vm_adc = box / "vm_adc.json"

            fake_home.mkdir()
            fake_bin.mkdir()
            fuse_dev.write_text("", encoding="utf-8")
            # Use default 764086051850 client WITH valid quota_project_id to verify --header X-Goog-User-Project!
            vm_adc.write_text(
                json.dumps(
                    {
                        "type": "authorized_user",
                        "client_id": account_store.DEFAULT_CLOUD_SDK_ADC_CLIENT_ID,
                        "client_secret": "csec-rclone",
                        "refresh_token": "rt-full-7",
                        "token_uri": f"http://127.0.0.1:{port}/token",
                        "quota_project_id": "valid-gcp-proj",
                    }
                ),
                encoding="utf-8",
            )

            # Mock fusermount3 and rclone executables.
            # Notice mock rclone spawns a background sleep child inheriting stdout/stderr to PROVE
            # we do NOT deadlock on subprocess.PIPE EOF like the broken prior implementation!
            fm = fake_bin / "fusermount3"
            fm.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fm.chmod(0o755)
            rc_bin = fake_bin / "rclone"
            rc_bin.write_text(
                f"#!/bin/sh\n(sleep 3) &\nprintf '%s\\n' \"$@\" > {str(rclone_args_log)!r}\ntouch {str(mounted_flag)!r}\nexit 0\n",
                encoding="utf-8",
            )
            rc_bin.chmod(0o755)

            os.environ["HOME"] = str(fake_home)
            os.environ["PATH"] = f"{fake_bin}:{old_env.get('PATH', '')}"
            os.environ["COLABD_VM_ADC_FILE"] = str(vm_adc)
            os.environ["COLABD_RCLONE_CONFIG_DIR"] = str(rc_cfg_dir)
            os.environ["COLABD_RCLONE_CACHE_DIR"] = str(rc_cache_dir)
            os.environ["COLABD_FUSE_DEV"] = str(fuse_dev)
            os.environ["COLABD_TOKEN_URI"] = f"http://127.0.0.1:{port}/token"
            os.environ["COLABD_TOKENINFO_URL"] = f"http://127.0.0.1:{port}/tokeninfo"
            os.environ["COLABD_DRIVE_API_BASE"] = f"http://127.0.0.1:{port}/drive/v3"
            os.environ["MAYA_SKIP_APT"] = "1"
            os.environ.pop("COLABD_DRIVE_QUOTA_PROJECT", None)
            os.environ.pop("GOOGLE_CLOUD_QUOTA_PROJECT", None)

            mount_src = colab_vm_auth.build_remote_rclone_mount_code(str(mp))
            compile(mount_src, "REMOTE_RCLONE_MOUNT_CODE", "exec")

            orig_ismount = os.path.ismount
            os.path.ismount = lambda p: (str(p) == str(mp) and mounted_flag.exists())
            try:
                # 1. Fresh mount succeeds rapidly (<2s even with background child!), passes --header X-Goog-User-Project!
                buf1 = io.StringIO()
                t0 = time.monotonic()
                with contextlib.redirect_stdout(buf1):
                    exec(compile(mount_src, "mount_1", "exec"), {"__name__": "__main__"})
                elapsed = time.monotonic() - t0
                out1 = buf1.getvalue()
                assert "COLABD_RCLONE_MOUNT_OK mounted" in out1, out1
                assert elapsed < 2.5, f"rclone mount blocked on daemon child stdout/stderr pipe ({elapsed:.2f}s)!"

                rclone_conf = rc_cfg_dir / "rclone.conf"
                assert rclone_conf.is_file()
                assert stat.S_IMODE(rclone_conf.stat().st_mode) == 0o600
                conf_txt = rclone_conf.read_text(encoding="utf-8")
                assert "[colabd_gdrive]" in conf_txt
                assert "type = drive" in conf_txt
                assert "scope = drive" in conf_txt
                assert f"client_id = {account_store.DEFAULT_CLOUD_SDK_ADC_CLIENT_ID}" in conf_txt
                assert "client_secret = csec-rclone" in conf_txt
                tok_line = next(ln for ln in conf_txt.splitlines() if ln.startswith("token = "))
                tok_obj = json.loads(tok_line[len("token = ") :])
                assert tok_obj["refresh_token"] == "rt-full-7"
                assert tok_obj["access_token"].startswith("ya29.mock.rt-full-7.")
                assert tok_obj["expiry"].endswith("Z")

                args_list = rclone_args_log.read_text(encoding="utf-8").splitlines()
                assert args_list[:3] == ["mount", "colabd_gdrive:", str(mp)]
                assert "--vfs-cache-mode" in args_list and "writes" in args_list
                assert "--daemon" in args_list and "--rc" in args_list and "--rc-no-auth" in args_list
                assert "--header" in args_list and "X-Goog-User-Project: valid-gcp-proj" in args_list
                assert (rc_cfg_dir / "rc_addr").is_file()
                assert (rc_cfg_dir / "mount_point").read_text(encoding="utf-8").strip() == str(mp)

                # 2. Second invocation detects already_mounted without re-running rclone
                rclone_args_log.unlink()
                buf2 = io.StringIO()
                with contextlib.redirect_stdout(buf2):
                    exec(compile(mount_src, "mount_2", "exec"), {"__name__": "__main__"})
                assert "COLABD_RCLONE_MOUNT_OK already_mounted" in buf2.getvalue()
                assert not rclone_args_log.exists()

                # 2b. Default 764086051850 client WITHOUT quota_project_id fails cleanly before launching rclone!
                mounted_flag.unlink()
                vm_adc.write_text(
                    json.dumps(
                        {
                            "type": "authorized_user",
                            "client_id": account_store.DEFAULT_CLOUD_SDK_ADC_CLIENT_ID,
                            "client_secret": "csec-rclone",
                            "refresh_token": "rt-full-7",
                            "token_uri": f"http://127.0.0.1:{port}/token",
                        }
                    ),
                    encoding="utf-8",
                )
                buf2b = io.StringIO()
                with contextlib.redirect_stdout(buf2b):
                    exec(compile(mount_src, "mount_2b", "exec"), {"__name__": "__main__"})
                assert "COLABD_RCLONE_MOUNT_FAIL quota_project_required" in buf2b.getvalue(), buf2b.getvalue()
                assert not rclone_args_log.exists()

                # 3. Missing /dev/fuse fails cleanly and does not leave a fake empty mount dir
                mp2 = box / "drive2" / "MyDrive"
                os.environ["COLABD_FUSE_DEV"] = str(box / "no_such_fuse")
                buf3 = io.StringIO()
                with contextlib.redirect_stdout(buf3):
                    exec(
                        compile(colab_vm_auth.build_remote_rclone_mount_code(str(mp2)), "mount_3", "exec"),
                        {"__name__": "__main__"},
                    )
                assert "COLABD_RCLONE_MOUNT_FAIL no_dev_fuse" in buf3.getvalue()
                assert not mp2.exists()

                # 4. Verify remote_supervisor._refresh_rclone_vfs() handles newly created folders
                #    returning "file does not exist" by refreshing parent prefixes top-down!
                (rc_cache_dir / "cached.bin").write_bytes(b"x" * (12 * 1024 * 1024))
                os.environ["COLABD_RCLONE_RC_ADDR"] = f"127.0.0.1:{port}"
                os.environ["COLABD_DRIVEFS_CACHE_DIR"] = str(box / "empty_drivefs")
                os.environ["MAYA_DRIVE_MOUNT_ROOT"] = str(mp)
                sup_ns: dict = {"__name__": "test_rclone_sup"}
                sup_src = (ROOT_DIR / "lib" / "remote_supervisor.py").read_text(encoding="utf-8")
                exec(compile(sup_src, "remote_supervisor.py", "exec"), sup_ns)
                assert sup_ns["_measure_drivefs_cache_gb"]() >= 0.01

                rc_calls.clear()
                assert sup_ns["_refresh_rclone_vfs"]("maya-models/Mix-128G") is True
                vfs_dirs = [c["body"].get("dir", "") for c in rc_calls if c["path"] == "/vfs/refresh"]
                # First tries leaf ("file does not exist"), then walks top-down: "", "maya-models", "maya-models/Mix-128G"
                assert vfs_dirs == ["maya-models/Mix-128G", "", "maya-models", "maya-models/Mix-128G"], vfs_dirs

                # 5. Verify flush_drivefs_before_exit() unmounts rclone and deletes rc_addr / mount_point markers!
                mounted_flag.write_text("", encoding="utf-8")
                sup_ns["_wrote_via_fuse"] = True
                sup_ns["flush_drivefs_before_exit"]()
                assert not (rc_cfg_dir / "rc_addr").exists(), "Stale rc_addr marker was not deleted on unmount!"
                assert not (rc_cfg_dir / "mount_point").exists(), "Stale mount_point marker was not deleted on unmount!"
            finally:
                os.path.ismount = orig_ismount
    finally:
        os.environ.clear()
        os.environ.update(old_env)
        srv.shutdown()
        srv.server_close()


def test_local_quota_project_propagated_to_remote_scripts() -> None:
    """Verify local COLABD_DRIVE_QUOTA_PROJECT / GOOGLE_CLOUD_QUOTA_PROJECT is baked into
    remote check & rclone mount scripts (surviving empty remote VM env, taking precedence over
    stale/missing ADC quota_project_id, while still allowing remote VM env override).
    """
    srv, rc_calls = _start_mock_oauth_server()
    port = srv.server_address[1]
    old_env = dict(os.environ)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            box = pathlib.Path(tmp)
            fake_home = box / "home"
            fake_bin = box / "bin"
            rc_cfg_dir = box / "rclone_cfg"
            rc_cache_dir = box / "rclone_cache"
            mp = box / "drive" / "MyDrive"
            fuse_dev = box / "fake_dev_fuse"
            mounted_flag = box / "rclone_mounted.flag"
            rclone_args_log = box / "rclone_args.txt"
            vm_adc = box / "vm_adc.json"

            fake_home.mkdir()
            fake_bin.mkdir()
            fuse_dev.write_text("", encoding="utf-8")

            fm = fake_bin / "fusermount3"
            fm.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fm.chmod(0o755)
            rc_bin = fake_bin / "rclone"
            rc_bin.write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {str(rclone_args_log)!r}\ntouch {str(mounted_flag)!r}\nexit 0\n",
                encoding="utf-8",
            )
            rc_bin.chmod(0o755)

            os.environ["HOME"] = str(fake_home)
            os.environ["PATH"] = f"{fake_bin}:{old_env.get('PATH', '')}"
            os.environ["COLABD_VM_ADC_FILE"] = str(vm_adc)
            os.environ["COLABD_RCLONE_CONFIG_DIR"] = str(rc_cfg_dir)
            os.environ["COLABD_RCLONE_CACHE_DIR"] = str(rc_cache_dir)
            os.environ["COLABD_FUSE_DEV"] = str(fuse_dev)
            os.environ["COLABD_TOKEN_URI"] = f"http://127.0.0.1:{port}/token"
            os.environ["COLABD_TOKENINFO_URL"] = f"http://127.0.0.1:{port}/tokeninfo"
            os.environ["COLABD_DRIVE_API_BASE"] = f"http://127.0.0.1:{port}/drive/v3"
            os.environ["COLABD_DISABLE_GCLOUD_TOKEN_FALLBACK"] = "1"
            os.environ["MAYA_SKIP_APT"] = "1"
            os.environ.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
            os.environ.pop("COLABD_DRIVE_QUOTA_PROJECT", None)
            os.environ.pop("GOOGLE_CLOUD_QUOTA_PROJECT", None)

            def exec_in_isolated_remote_vm(code: str, remote_env_override: dict[str, str] | None = None) -> str:
                """Execute remote script with local quota project env vars stripped, simulating a real Colab VM."""
                saved_qp = os.environ.pop("COLABD_DRIVE_QUOTA_PROJECT", None)
                saved_gqp = os.environ.pop("GOOGLE_CLOUD_QUOTA_PROJECT", None)
                try:
                    if remote_env_override:
                        os.environ.update(remote_env_override)
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        exec(compile(code, "isolated_remote_vm", "exec"), {"__name__": "__main__"})
                    return buf.getvalue()
                finally:
                    os.environ.pop("COLABD_DRIVE_QUOTA_PROJECT", None)
                    os.environ.pop("GOOGLE_CLOUD_QUOTA_PROJECT", None)
                    if saved_qp is not None:
                        os.environ["COLABD_DRIVE_QUOTA_PROJECT"] = saved_qp
                    if saved_gqp is not None:
                        os.environ["GOOGLE_CLOUD_QUOTA_PROJECT"] = saved_gqp

            # 1. Remote ADC has default 764086051850 client with NO quota_project_id
            #    (exact output of interactive google.colab.auth.authenticate_user())
            adc_no_qp = {
                "type": "authorized_user",
                "client_id": account_store.DEFAULT_CLOUD_SDK_ADC_CLIENT_ID,
                "client_secret": "csec",
                "refresh_token": "rt-full-7",
            }
            vm_adc.write_text(json.dumps(adc_no_qp), encoding="utf-8")

            # Backward-compatible REMOTE_CHECK_CODE (no baked quota project) still reports quota_project_required
            assert "COLABD_VM_DRIVE_AUTH_QUOTA_PROJECT_REQUIRED" in exec_in_isolated_remote_vm(
                colab_vm_auth.REMOTE_CHECK_CODE
            )
            # Parameterized build_remote_check_code bakes quota project so isolated remote VM succeeds
            assert "COLABD_VM_DRIVE_AUTH_OK" in exec_in_isolated_remote_vm(
                colab_vm_auth.build_remote_check_code(quota_project_id="valid-gcp-proj")
            )

            # 2. Remote ADC has STALE/BAD quota_project_id -> baked local quota project overrides it!
            adc_stale_qp = {**adc_no_qp, "quota_project_id": "stale-bad-proj"}
            vm_adc.write_text(json.dumps(adc_stale_qp), encoding="utf-8")
            assert "COLABD_VM_DRIVE_AUTH_QUOTA_PROJECT_REQUIRED" in exec_in_isolated_remote_vm(
                colab_vm_auth.build_remote_check_code()
            )
            assert "COLABD_VM_DRIVE_AUTH_OK" in exec_in_isolated_remote_vm(
                colab_vm_auth.build_remote_check_code(quota_project_id="valid-gcp-proj")
            )

            # 3. Remote VM environment variable STILL overrides baked quota project (both directions)
            assert "COLABD_VM_DRIVE_AUTH_OK" in exec_in_isolated_remote_vm(
                colab_vm_auth.build_remote_check_code(quota_project_id="stale-bad-proj"),
                remote_env_override={"COLABD_DRIVE_QUOTA_PROJECT": "valid-gcp-proj"},
            )
            assert "COLABD_VM_DRIVE_AUTH_QUOTA_PROJECT_REQUIRED" in exec_in_isolated_remote_vm(
                colab_vm_auth.build_remote_check_code(quota_project_id="valid-gcp-proj"),
                remote_env_override={"COLABD_DRIVE_QUOTA_PROJECT": "wrong-remote-proj"},
            )

            # 3b. Path 2 (google.auth.default fallback without ADC file on disk) also applies baked quota project
            #     over stale creds.quota_project_id
            ga_tok, _, _ = account_store.refresh_access_token_from_minimal_adc(
                {**adc_no_qp, "token_uri": f"http://127.0.0.1:{port}/token"},
                scopes=[account_store.SCOPE_DRIVE_FULL],
            )
            vm_adc.unlink()

            class FakeDefaultDriveCreds:
                valid = True
                token = ga_tok
                granted_scopes = [account_store.SCOPE_DRIVE_FULL]
                quota_project_id = "stale-bad-proj"

                def refresh(self, _req):
                    pass

            fake_ga = types.ModuleType("google.auth")
            fake_ga.default = lambda scopes=None: (FakeDefaultDriveCreds(), None)  # type: ignore[attr-defined]
            fake_ga_tr = types.ModuleType("google.auth.transport")
            fake_ga_req = types.ModuleType("google.auth.transport.requests")
            fake_ga_req.Request = object  # type: ignore[attr-defined]
            fake_google = types.ModuleType("google")
            fake_google.auth = fake_ga  # type: ignore[attr-defined]
            fake_ga.transport = fake_ga_tr  # type: ignore[attr-defined]
            fake_ga_tr.requests = fake_ga_req  # type: ignore[attr-defined]
            saved_mods = {
                k: sys.modules.get(k)
                for k in ("google", "google.auth", "google.auth.transport", "google.auth.transport.requests")
            }
            sys.modules["google"] = fake_google
            sys.modules["google.auth"] = fake_ga
            sys.modules["google.auth.transport"] = fake_ga_tr
            sys.modules["google.auth.transport.requests"] = fake_ga_req
            try:
                out_ga_missing_qp = exec_in_isolated_remote_vm(colab_vm_auth.build_remote_check_code())
                assert "COLABD_VM_DRIVE_AUTH_QUOTA_PROJECT_REQUIRED" in out_ga_missing_qp, out_ga_missing_qp
                out_ga_ok = exec_in_isolated_remote_vm(
                    colab_vm_auth.build_remote_check_code(quota_project_id="valid-gcp-proj")
                )
                assert "COLABD_VM_DRIVE_AUTH_OK" in out_ga_ok, out_ga_ok
            finally:
                for k, v in saved_mods.items():
                    if v is None:
                        sys.modules.pop(k, None)
                    else:
                        sys.modules[k] = v

            # 3c. Path 3 (gcloud auth print-access-token fallback) ALSO applies baked local quota project
            #     and still respects remote GOOGLE_CLOUD_QUOTA_PROJECT override!
            mock_gcloud = fake_bin / "gcloud"
            mock_gcloud.write_text(
                f"#!/bin/sh\nif [ \"$1\" = \"auth\" ] && [ \"$2\" = \"print-access-token\" ]; then\n  printf '%s\\n' {ga_tok!r}\n  exit 0\nfi\nexit 1\n",
                encoding="utf-8",
            )
            mock_gcloud.chmod(0o755)
            # Block google.auth import so Path 2 skips straight to Path 3 (gcloud CLI fallback)
            saved_ga_mod = sys.modules.get("google.auth")
            sys.modules["google.auth"] = None  # type: ignore[assignment]
            os.environ["COLABD_DISABLE_GCLOUD_TOKEN_FALLBACK"] = "0"
            try:
                out_gc_no_qp = exec_in_isolated_remote_vm(colab_vm_auth.build_remote_check_code())
                assert "COLABD_VM_DRIVE_AUTH_QUOTA_PROJECT_REQUIRED" in out_gc_no_qp, out_gc_no_qp
                out_gc_baked = exec_in_isolated_remote_vm(
                    colab_vm_auth.build_remote_check_code(quota_project_id="valid-gcp-proj")
                )
                assert "COLABD_VM_DRIVE_AUTH_OK" in out_gc_baked, out_gc_baked
                out_gc_env = exec_in_isolated_remote_vm(
                    colab_vm_auth.build_remote_check_code(quota_project_id="stale-bad-proj"),
                    remote_env_override={"GOOGLE_CLOUD_QUOTA_PROJECT": "valid-gcp-proj"},
                )
                assert "COLABD_VM_DRIVE_AUTH_OK" in out_gc_env, out_gc_env
            finally:
                os.environ["COLABD_DISABLE_GCLOUD_TOKEN_FALLBACK"] = "1"
                if saved_ga_mod is None:
                    sys.modules.pop("google.auth", None)
                else:
                    sys.modules["google.auth"] = saved_ga_mod
                mock_gcloud.unlink(missing_ok=True)

            # 3d. Embedded CR/LF whitespace in quota_project_id is stripped cleanly before baking
            vm_adc.write_text(json.dumps(adc_stale_qp), encoding="utf-8")
            assert "COLABD_VM_DRIVE_AUTH_OK" in exec_in_isolated_remote_vm(
                colab_vm_auth.build_remote_check_code(quota_project_id="  valid-gcp-proj\r\n")
            )

            # 4. End-to-end cmd_check, cmd_auth (interactive), and cmd_mount_drive with an isolated remote kernel
            class IsolatedRemoteKernelClient:
                def __init__(self, on_remote_auth=None) -> None:
                    self._manager = FakeManager(FakeWSClient())
                    self.calls: list[str] = []
                    self.on_remote_auth = on_remote_auth

                def execute_interactive(
                    self,
                    code: str,
                    allow_stdin: bool = False,
                    timeout: float | None = None,
                    output_hook=None,
                    stdin_hook=None,
                    store_history: bool = True,
                ):
                    self.calls.append(code)
                    if code == colab_vm_auth.REMOTE_AUTH_CODE and self.on_remote_auth is not None:
                        self.on_remote_auth()
                        out_txt = "Interactive authenticate_user() completed.\n"
                    else:
                        out_txt = exec_in_isolated_remote_vm(code)
                    if output_hook and out_txt:
                        output_hook(
                            {
                                "header": {"msg_type": "stream"},
                                "content": {"name": "stdout", "text": out_txt},
                            }
                        )
                    return {"content": {"status": "ok"}}

            class IsolatedTrackedRuntime:
                def __init__(self, kc: IsolatedRemoteKernelClient) -> None:
                    self.kernel_client = kc
                    self.stop_calls: list[bool] = []

                def stop(self, shutdown_kernel: bool = False) -> None:
                    self.stop_calls.append(shutdown_kernel)

            orig_open = colab_vm_auth._open_runtime
            orig_ismount = os.path.ismount
            os.path.ismount = lambda p: (str(p) == str(mp) and mounted_flag.exists())
            try:
                # 4a. cmd_check with local COLABD_DRIVE_QUOTA_PROJECT overrides stale remote ADC quota_project_id
                os.environ["COLABD_DRIVE_QUOTA_PROJECT"] = "valid-gcp-proj"
                rt_chk = IsolatedTrackedRuntime(IsolatedRemoteKernelClient())
                colab_vm_auth._open_runtime = lambda _c, _a, _s: (rt_chk, None, "sess-qp")
                assert colab_vm_auth.cmd_check(argparse.Namespace(config=None, auth="oauth2", session="sess-qp")) == 0
                assert rt_chk.stop_calls == [True]

                # 4b. cmd_check with local GOOGLE_CLOUD_QUOTA_PROJECT fallback (when COLABD_DRIVE_QUOTA_PROJECT unset)
                os.environ.pop("COLABD_DRIVE_QUOTA_PROJECT", None)
                os.environ["GOOGLE_CLOUD_QUOTA_PROJECT"] = "valid-gcp-proj"
                rt_gqp = IsolatedTrackedRuntime(IsolatedRemoteKernelClient())
                colab_vm_auth._open_runtime = lambda _c, _a, _s: (rt_gqp, None, "sess-qp")
                assert colab_vm_auth.cmd_check(argparse.Namespace(config=None, auth="oauth2", session="sess-qp")) == 0
                os.environ.pop("GOOGLE_CLOUD_QUOTA_PROJECT", None)

                # 4c. Interactive cmd_auth writes ADC WITHOUT quota_project_id; post-auth check MUST pass
                #     using baked local COLABD_DRIVE_QUOTA_PROJECT (even though remote VM env has none!)
                vm_adc.unlink()
                os.environ["COLABD_DRIVE_QUOTA_PROJECT"] = "valid-gcp-proj"
                rt_auth = IsolatedTrackedRuntime(
                    IsolatedRemoteKernelClient(
                        on_remote_auth=lambda: vm_adc.write_text(json.dumps(adc_no_qp), encoding="utf-8")
                    )
                )
                colab_vm_auth._open_runtime = lambda _c, _a, _s: (rt_auth, None, "sess-qp")
                auth_rc = colab_vm_auth.cmd_auth(
                    argparse.Namespace(
                        config=None,
                        auth="oauth2",
                        session="sess-qp",
                        force=True,
                        interactive=True,
                        no_interactive=False,
                        timeout=30.0,
                    )
                )
                assert auth_rc == 0, f"Interactive cmd_auth failed despite local DRIVE_QUOTA_PROJECT: rc={auth_rc}"
                assert rt_auth.stop_calls == [True]

                # 4d. cmd_mount_drive after interactive auth (ADC has NO quota_project_id) MUST bake local
                #     COLABD_DRIVE_QUOTA_PROJECT and pass `--header X-Goog-User-Project: valid-gcp-proj` to rclone!
                rc_calls.clear()
                rt_mnt = IsolatedTrackedRuntime(IsolatedRemoteKernelClient())
                colab_vm_auth._open_runtime = lambda _c, _a, _s: (rt_mnt, None, "sess-qp")
                mnt_rc = colab_vm_auth.cmd_mount_drive(
                    argparse.Namespace(
                        config=None,
                        auth="oauth2",
                        session="sess-qp",
                        mount_point=str(mp),
                        timeout=30.0,
                        quiet=True,
                    )
                )
                assert mnt_rc == 0, f"cmd_mount_drive failed despite local DRIVE_QUOTA_PROJECT: rc={mnt_rc}"
                assert rt_mnt.stop_calls == [True]
                args_list = rclone_args_log.read_text(encoding="utf-8").splitlines()
                assert "--header" in args_list and "X-Goog-User-Project: valid-gcp-proj" in args_list, args_list

                # 4e. cmd_mount_drive also overrides stale quota_project_id in remote ADC JSON
                mounted_flag.unlink()
                rclone_args_log.unlink()
                vm_adc.write_text(json.dumps(adc_stale_qp), encoding="utf-8")
                rt_mnt2 = IsolatedTrackedRuntime(IsolatedRemoteKernelClient())
                colab_vm_auth._open_runtime = lambda _c, _a, _s: (rt_mnt2, None, "sess-qp")
                mnt_rc2 = colab_vm_auth.cmd_mount_drive(
                    argparse.Namespace(
                        config=None,
                        auth="oauth2",
                        session="sess-qp",
                        mount_point=str(mp),
                        timeout=30.0,
                        quiet=True,
                    )
                )
                assert mnt_rc2 == 0
                args_list2 = rclone_args_log.read_text(encoding="utf-8").splitlines()
                assert "--header" in args_list2 and "X-Goog-User-Project: valid-gcp-proj" in args_list2, args_list2

                # 4f. build_remote_rclone_mount_code still allows remote VM env to override baked quota project
                mounted_flag.unlink()
                rclone_args_log.unlink()
                out_override = exec_in_isolated_remote_vm(
                    colab_vm_auth.build_remote_rclone_mount_code(str(mp), quota_project_id="stale-bad-proj"),
                    remote_env_override={"COLABD_DRIVE_QUOTA_PROJECT": "valid-gcp-proj"},
                )
                assert "COLABD_RCLONE_MOUNT_OK mounted" in out_override, out_override
                args_list3 = rclone_args_log.read_text(encoding="utf-8").splitlines()
                assert "X-Goog-User-Project: valid-gcp-proj" in args_list3, args_list3

                # 4g. Multi-candidate ADC fallback in build_remote_rclone_mount_code & cmd_mount_drive:
                #     Candidate 1 (COLABD_VM_ADC_FILE) has stale 6-scope rt-only-6, while Candidate 2
                #     (~/.config/gcloud/application_default_credentials.json) has valid 7-scope adc_no_qp ->
                #     MUST skip Candidate 1, succeed on Candidate 2 with baked local quota project!
                mounted_flag.unlink()
                rclone_args_log.unlink()
                vm_adc.write_text(
                    json.dumps(
                        {
                            "type": "authorized_user",
                            "client_id": account_store.DEFAULT_CLOUD_SDK_ADC_CLIENT_ID,
                            "client_secret": "csec",
                            "refresh_token": "rt-only-6",
                        }
                    ),
                    encoding="utf-8",
                )
                gcloud_adc_fallback = fake_home / ".config" / "gcloud" / "application_default_credentials.json"
                gcloud_adc_fallback.parent.mkdir(parents=True, exist_ok=True)
                gcloud_adc_fallback.write_text(json.dumps(adc_no_qp), encoding="utf-8")
                os.environ["COLABD_DRIVE_QUOTA_PROJECT"] = "valid-gcp-proj"
                rt_mnt_fb = IsolatedTrackedRuntime(IsolatedRemoteKernelClient())
                colab_vm_auth._open_runtime = lambda _c, _a, _s: (rt_mnt_fb, None, "sess-qp")
                mnt_fb_rc = colab_vm_auth.cmd_mount_drive(
                    argparse.Namespace(
                        config=None,
                        auth="oauth2",
                        session="sess-qp",
                        mount_point=str(mp),
                        timeout=30.0,
                        quiet=True,
                    )
                )
                assert mnt_fb_rc == 0, f"cmd_mount_drive failed to fall back to second ADC candidate: rc={mnt_fb_rc}"
                args_list4 = rclone_args_log.read_text(encoding="utf-8").splitlines()
                assert "X-Goog-User-Project: valid-gcp-proj" in args_list4, args_list4
                gcloud_adc_fallback.unlink()
            finally:
                colab_vm_auth._open_runtime = orig_open
                os.path.ismount = orig_ismount
    finally:
        os.environ.clear()
        os.environ.update(old_env)
        srv.shutdown()
        srv.server_close()


if __name__ == "__main__":
    test_input_request_url_and_reply()
    test_ctrl_c_interrupts_remote_kernel()
    test_supervisor_401_token_refresh_mid_upload()
    test_account_store_6_required_scopes_and_minimal_adc_stripping()
    test_oauth_direct_inspect_drive_scope_and_7scope_login()
    test_remote_check_code_and_supervisor_reject_non_drive_scope()
    test_silent_provision_contents_api_no_history_leak_and_kernel_shutdown()
    test_rclone_mount_code_and_supervisor_vfs_refresh()
    test_local_quota_project_propagated_to_remote_scripts()
    print("VM_AUTH_AND_401_REFRESH_TESTS_OK")
