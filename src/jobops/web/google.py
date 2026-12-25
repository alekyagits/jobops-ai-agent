"""Sign in with Google: OpenID Connect, authorization code flow with PKCE (JOB-101).

1. ``start`` makes three random values and the address at Google. The values go into a
   short-lived cookie, so only the browser that started a sign-in can finish it.
2. Google sends the browser back with a code. ``finish`` checks the ``state``, then trades
   the code, the client secret and the PKCE verifier for an ID token, server to server.
3. The claims of the token are checked: issued by Google, for this app, for this sign-in, not
   expired, and for a verified address.

The signature of the token is not checked, because it comes straight from Google over TLS;
the standard allows exactly that (OpenID Connect Core 3.1.3.7, point 6). A token from
anywhere else must never be passed to ``read_token``.

JobOps asks for the address only, stores no Google token and logs none of this.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast
from urllib.parse import urlencode

import httpx2 as httpx

from jobops.accounts import GoogleAccount

AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"  # noqa: S105 - an address
ISSUERS = ("https://accounts.google.com", "accounts.google.com")
CLOCKS_DIFFER = timedelta(minutes=1)


class SignInFailed(Exception):
    """Why this sign-in cannot be finished, in words for the person."""


@dataclass(frozen=True)
class Client:
    """The OAuth client of this installation."""

    id: str
    secret: str
    callback: str  # the address Google sends the browser back to


@dataclass(frozen=True)
class Attempt:
    """The random values of one sign-in, kept in the browser until it returns."""

    state: str
    nonce: str
    verifier: str

    @classmethod
    def new(cls) -> Attempt:
        return cls(*(secrets.token_urlsafe(32) for _ in range(3)))

    @classmethod
    def from_cookie(cls, cookie: str) -> Attempt | None:
        parts = cookie.split(".")
        return cls(*parts) if len(parts) == 3 and all(len(p) >= 32 for p in parts) else None

    @property
    def cookie(self) -> str:
        return f"{self.state}.{self.nonce}.{self.verifier}"


def _base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def start(client: Client, attempt: Attempt) -> str:
    """Where to send the browser."""
    return f"{AUTHORIZE}?" + urlencode(
        {
            "client_id": client.id,
            "redirect_uri": client.callback,
            "response_type": "code",
            "scope": "openid email",
            "state": attempt.state,
            "nonce": attempt.nonce,
            "code_challenge": _base64url(hashlib.sha256(attempt.verifier.encode()).digest()),
            "code_challenge_method": "S256",
            "prompt": "select_account",  # a person can have two accounts
        }
    )


def finish(
    client: Client,
    attempt: Attempt | None,
    answer: Mapping[str, str],
    now: datetime,
    transport: httpx.BaseTransport | None = None,
) -> GoogleAccount:
    """The checked Google account, from the query Google sent the browser back with."""
    if attempt is None or not hmac.compare_digest(
        answer.get("state", "").encode(), attempt.state.encode()
    ):
        raise SignInFailed("This sign-in took too long or began in another window. Try again.")
    code = answer.get("code", "")
    if not code:  # with "error" instead, such as access_denied
        raise SignInFailed("Google did not sign you in. Try again.")
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client.id,
        "client_secret": client.secret,
        "redirect_uri": client.callback,
        "code_verifier": attempt.verifier,
    }
    try:
        with httpx.Client(transport=transport, timeout=10, follow_redirects=False) as http:
            response = http.post(TOKEN, data=form)
            body: Any = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise SignInFailed("Google cannot be reached at the moment. Try again.") from exc
    token = cast("dict[str, Any]", body).get("id_token") if isinstance(body, dict) else None
    if response.status_code != 200 or not isinstance(token, str):
        raise SignInFailed("Google did not accept this sign-in. Try again.")
    return read_token(token, client.id, attempt.nonce, now)


def read_token(token: str, client_id: str, nonce: str, now: datetime) -> GoogleAccount:
    """The account in an ID token that came straight from Google."""
    wrong = SignInFailed("Google's answer does not fit this sign-in. Try again.")
    try:
        payload = token.split(".")[1]
        decoded: Any = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError, binascii.Error) as exc:
        raise wrong from exc
    if not isinstance(decoded, dict):
        raise wrong
    claims = cast("dict[str, Any]", decoded)
    sub, email, expires = claims.get("sub"), claims.get("email"), claims.get("exp")
    if (
        claims.get("iss") not in ISSUERS
        or claims.get("aud") != client_id
        or claims.get("azp", client_id) != client_id
        or not hmac.compare_digest(str(claims.get("nonce", "")).encode(), nonce.encode())
        or not isinstance(expires, int | float)
        or expires <= (now - CLOCKS_DIFFER).timestamp()
        or not (isinstance(sub, str) and sub)
        or not (isinstance(email, str) and email)
    ):
        raise wrong
    if claims.get("email_verified") is not True:
        raise SignInFailed("Google has not verified the address of this account.")
    by_google = email.lower().endswith("@gmail.com") or bool(claims.get("hd"))
    return GoogleAccount(sub, email, by_google)
