"""SAPI auth resource — session validation / server-side logout.

The interactive OIDC hand-off and token import live in :mod:`o2cloud.auth.oidc`;
this module owns the SAPI-side session checks once a ``validationKey`` is stored.
There is no server refresh for a ``validationKey`` (memo: "refresh by re-running
login when it 401s"), so :meth:`refresh` is intentionally a re-login prompt.
"""

from __future__ import annotations

from ..errors import AuthError
from .client import SapiClient
from .models import Account


class AuthApi:
    """SAPI session lifecycle over the profile resource."""

    def __init__(self, client: SapiClient) -> None:
        self._client = client

    def whoami(self) -> Account:
        """Validate the stored token and return the account identity.

        ``GET /sapi/profile?action=get`` — a 401 raises :class:`AuthError`; the
        absence of a token is already an :class:`AuthError` from the transport.
        """
        data = self._client.get("/profile", params={"action": "get"})
        return Account.model_validate(data)

    def refresh(self) -> None:
        """A ``validationKey`` cannot be refreshed server-side — re-login instead."""
        raise AuthError(
            "session cannot be refreshed automatically — run 'o2cloud login' again",
            detail={"reason": "validationKey has no refresh endpoint"},
        )

    def logout(self) -> None:
        """End the session on O2's server (``POST /sapi/login?action=logout``).

        Confirmed live on 2026-12-09: the call answers an empty ``data`` object and the
        same ``JSESSIONID``/``validationKey`` pair is rejected with HTTP 401 afterwards.
        It only ends *this* session; other sessions of the account (the web portal, other
        devices) stay open. An already-expired session raises :class:`AuthError`.

        Ending a session is safe to repeat, so transient network failures are retried.
        Removing the local keyring entries and ``session.json`` is the command layer's job.
        """
        self._client.post("/login", params={"action": "logout"}, idempotent=True)

    def session_is_active(self) -> bool:
        """Whether O2 still accepts the session (``False`` only on an explicit HTTP 401).

        Used to *confirm* a logout: an answer to the logout request is not proof by itself
        (a gateway can answer 2xx/404 with a JSON body that is not an error envelope). Any
        other failure (403, network, server error) propagates, because it proves nothing.
        """
        try:
            self._client.get("/profile", params={"action": "get"})
        except AuthError as exc:
            if exc.detail.get("http_status") == 401:
                return False
            raise
        return True


__all__ = ["AuthApi"]
