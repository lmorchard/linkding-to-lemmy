"""Minimal Lemmy v3 REST API client for linkding-to-lemmy."""

import base64
import hashlib
import hmac
import json
import os
import re
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

DEFAULT_INSTANCE = "https://lemmy.world"
USER_AGENT = "linkding-to-lemmy/0.1"
TIMEOUT = 30


class LemmyError(RuntimeError):
    pass


class LemmyAuthError(LemmyError):
    pass


def _is_invalid_jwt_http_error(code: int, detail: str) -> bool:
    if code in (401, 403):
        return True
    if code == 400:
        lower = (detail or "").lower()
        return any(
            marker in lower
            for marker in ("not_logged_in", "invalid_token", "couldnt_find_person")
        )
    return False


def generate_totp(
    secret: str,
    now: Optional[float] = None,
    step: int = 30,
    digits: int = 6,
) -> str:
    raw = secret.strip()
    if raw.lower().startswith("otpauth://"):
        parsed = urllib.parse.urlparse(raw)
        qs = urllib.parse.parse_qs(parsed.query)
        raw = (qs.get("secret") or [""])[0]
        if "period" in qs:
            step = int(qs["period"][0])
        if "digits" in qs:
            digits = int(qs["digits"][0])
    cleaned = re.sub(r"[\s-]+", "", raw).upper()
    if not cleaned:
        raise LemmyAuthError("Empty TOTP secret.")
    pad = (-len(cleaned)) % 8
    try:
        key = base64.b32decode(cleaned + ("=" * pad), casefold=True)
    except Exception as exc:
        raise LemmyAuthError(f"Invalid base32 TOTP secret: {exc}") from exc
    ts = time.time() if now is None else now
    counter = int(ts // step)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{code_int % (10 ** digits):0{digits}d}"


def resolve_totp_code(
    totp_token: Optional[str] = None,
    totp_secret: Optional[str] = None,
    now: Optional[float] = None,
) -> Optional[str]:
    if totp_secret and totp_secret.strip():
        return generate_totp(totp_secret, now=now)
    if totp_token and totp_token.strip():
        val = totp_token.strip()
        if re.fullmatch(r"\d{6}", val):
            return val
        return generate_totp(val, now=now)
    return None


class Client:
    def __init__(
        self,
        instance_url: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        totp_token: Optional[str] = None,
        totp_secret: Optional[str] = None,
        jwt: Optional[str] = None,
    ):
        self.base = (
            instance_url
            or os.environ.get("LEMMY_INSTANCE")
            or DEFAULT_INSTANCE
        ).rstrip("/")
        self.username = username or os.environ.get("LEMMY_USERNAME")
        self.password = password or os.environ.get("LEMMY_PASSWORD")
        self.totp_token = totp_token or os.environ.get("LEMMY_TOTP_TOKEN") or None
        self.totp_secret = totp_secret or os.environ.get("LEMMY_TOTP_SECRET") or None
        self.jwt = jwt or os.environ.get("LEMMY_JWT") or None
        self.logged_in_this_run = False

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
        auth: bool = False,
        _retried_auth: bool = False,
    ) -> Any:
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", USER_AGENT)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if auth:
            if not self.jwt:
                self.login()
            req.add_header("Authorization", "Bearer " + str(self.jwt))
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:400].decode("utf-8", "replace")
            if _is_invalid_jwt_http_error(exc.code, detail):
                if (
                    auth
                    and not _retried_auth
                    and self.username
                    and self.password
                ):
                    self.jwt = None
                    self.login()
                    return self._request(
                        method,
                        path,
                        params=params,
                        body=body,
                        auth=True,
                        _retried_auth=True,
                    )
                raise LemmyAuthError(f"{method} {path} -> HTTP {exc.code}: {detail}") from exc
            raise LemmyError(f"{method} {path} -> HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise LemmyError(f"{method} {url} failed: {exc.reason}") from exc

    def login(self) -> str:
        if not self.username or not self.password:
            raise LemmyAuthError(
                "LEMMY_USERNAME and LEMMY_PASSWORD (or LEMMY_JWT) must be set."
            )
        payload: Dict[str, Any] = {
            "username_or_email": self.username,
            "password": self.password,
        }
        totp_code = resolve_totp_code(
            totp_token=self.totp_token,
            totp_secret=self.totp_secret,
        )
        if totp_code:
            payload["totp_2fa_token"] = totp_code
        try:
            resp = self._request("POST", "/api/v3/user/login", body=payload, auth=False)
        except LemmyAuthError:
            raise
        except LemmyError as exc:
            raise LemmyAuthError(str(exc)) from exc
        jwt = (resp or {}).get("jwt")
        if not jwt:
            raise LemmyAuthError("Lemmy login returned no jwt token.")
        self.jwt = jwt
        self.logged_in_this_run = True
        return jwt

    def resolve_community_id(self, community_name: str) -> int:
        resp = self._request(
            "GET",
            "/api/v3/community",
            params={"name": community_name},
            auth=False,
        )
        cid = ((resp or {}).get("community_view") or {}).get("community", {}).get("id")
        if not cid:
            raise LemmyError(f"Could not resolve community id for '{community_name}'")
        return int(cid)

    def recent_community_urls(self, community_id: int, limit: int = 25) -> List[str]:
        resp = self._request(
            "GET",
            "/api/v3/post/list",
            params={
                "community_id": community_id,
                "sort": "New",
                "limit": limit,
            },
            auth=False,
        )
        urls: List[str] = []
        for item in (resp or {}).get("posts") or []:
            u = (item.get("post") or {}).get("url")
            if u:
                urls.append(u)
        return urls

    def create_post(
        self,
        community_id: int,
        name: str,
        url: str,
        body: Optional[str] = None,
        language_id: int = 37,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "community_id": community_id,
            "name": name,
            "url": url,
            "language_id": language_id,
        }
        if body:
            payload["body"] = body

        resp = self._request("POST", "/api/v3/post", body=payload, auth=True)
        post = ((resp or {}).get("post_view") or {}).get("post") or {}
        post_id = post.get("id")
        ap_id = post.get("ap_id")
        post_url = f"{self.base}/post/{post_id}" if post_id else ap_id
        return {
            "post_id": post_id,
            "post_url": post_url,
            "ap_id": ap_id,
        }
