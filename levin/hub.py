"""Hub transport. Only account and write requests carry a bearer token."""

import getpass
import hashlib
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import quote

import httpx


def digest(value):
    key = value.removeprefix("sha256:")
    if not re.fullmatch("[a-f0-9]{64}", key):
        raise ValueError("Expected a lowercase SHA-256 digest")
    return key


class HubError(RuntimeError):
    def __init__(self, response):
        self.status = response.status_code
        try:
            detail = response.json()["detail"]
        except (ValueError, KeyError, TypeError):
            detail = response.reason_phrase
        if self.status == 401:
            detail = f"{detail}. Run levin login."
        super().__init__(f"Hub {self.status}: {detail}")


class Hub:
    def __init__(self):
        self.url = os.getenv("LEVIN_HUB_URL", "http://127.0.0.1:8080").rstrip("/")
        url = httpx.URL(self.url)
        if (
            not url.host
            or url.userinfo
            or url.query
            or url.fragment
            or url.scheme not in ("https", "http")
        ):
            raise ValueError("Invalid LEVIN_HUB_URL")
        root = Path(os.getenv("XDG_CONFIG_HOME", Path.home() / ".config"))
        self.session = (
            root / "levin" / (hashlib.sha256(self.url.encode()).hexdigest() + ".token")
        )

    def _token(self):
        token = os.getenv("LEVIN_HUB_TOKEN")
        if not token and self.session.exists():
            token = self.session.read_text().strip()
        if not token:
            raise ValueError("Run levin login first")
        return token

    def request(
        self,
        method,
        path,
        body=None,
        *,
        auth=False,
        token=None,
        params=None,
        files=None,
    ):
        headers = {}
        if auth or token or path == "auth/login":
            url = httpx.URL(self.url)
            if url.scheme == "http" and url.host not in {
                "localhost",
                "127.0.0.1",
                "::1",
            }:
                raise ValueError("Use HTTPS for remote Hub credentials")
        if auth or token:
            headers["Authorization"] = "Bearer " + (token or self._token())
        # Never follow a redirect with a password or bearer credential.
        r = httpx.request(
            method,
            f"{self.url}/v1/{path}",
            json=body,
            files=files,
            params=params,
            headers=headers,
            timeout=30,
            follow_redirects=False,
        )
        if not r.is_success:
            raise HubError(r)
        return r.json() if r.content else None

    def login(self, email, username):
        if os.getenv("LEVIN_HUB_TOKEN"):
            raise ValueError("Unset LEVIN_HUB_TOKEN before interactive login")
        email = email or input("Email: ").strip()
        session = self.request(
            "POST", "auth/login", {"email": email, "password": getpass.getpass()}
        )
        token = session["access_token"]
        self.session.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(
            "w", dir=self.session.parent, delete=False
        ) as f:
            f.write(token)
        Path(f.name).replace(self.session)
        user = self.request("GET", "me", token=token)
        if not user["username"]:
            username = username or input("Public username: ").strip()
            self.request("PUT", "me/username", {"username": username}, token=token)
            user["username"] = username
        return user

    def logout(self):
        try:
            self.request("POST", "auth/logout", auth=True)
        except HubError as exc:
            if exc.status != 401:
                raise
        if not os.getenv("LEVIN_HUB_TOKEN"):
            self.session.unlink(missing_ok=True)

    def get(self, kind, key):
        key = digest(key)
        item = self.request("GET", f"public/{kind}/{key}")
        if item["kind"] != kind or item["sha256"] != key or not item["publications"]:
            raise ValueError("Unexpected Hub response")
        return item

    def search(self, kind, q, limit, offset):
        return self.request(
            "GET", "public", params=dict(kind=kind, q=q, limit=limit, offset=offset)
        )

    def publish(self, kind, body):
        return self.request("POST", kind + "s", body, auth=True)

    def host_artifact(self, path, sha256, readme):
        with path.open("rb") as file:
            size = os.fstat(file.fileno()).st_size
            session = self.request(
                "POST",
                "artifact-uploads",
                {"sha256": sha256, "size": size, "readme": readme},
                auth=True,
            )
            upload = session["upload"]
            url = httpx.URL(upload["url"])
            if (
                not url.host
                or url.userinfo
                or url.fragment
                or (
                    url.scheme != "https"
                    and (
                        url.scheme != "http"
                        or url.host not in {"localhost", "127.0.0.1", "::1"}
                    )
                )
            ):
                raise ValueError(
                    "Expected an HTTPS upload URL or a loopback HTTP upload URL"
                )
            headers = httpx.Headers(upload["headers"])
            headers.setdefault("Content-Length", str(size))
            response = httpx.request(
                upload["method"],
                url,
                headers=headers,
                content=iter(lambda: file.read(1024 * 1024), b""),
                timeout=30,
                follow_redirects=False,
            )
            if not response.is_success:
                raise HubError(response)
        upload_id = quote(session["upload_id"], safe="")
        return self.request("POST", f"artifact-uploads/{upload_id}/complete", auth=True)
