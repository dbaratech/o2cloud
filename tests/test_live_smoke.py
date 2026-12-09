"""Opt-in live read-only smoke test against a real O2 Cloud session.

Skipped by default and never executed in CI. To run manually after logging in
(or with ``O2CLOUD_COOKIE`` and ``O2CLOUD_TOKEN`` exported in the environment)::

    O2CLOUD_LIVE=1 uv run pytest -m live -v
"""

from __future__ import annotations

import os

import pytest

from o2cloud.config import DEFAULT_PROFILE, load_config
from o2cloud.secrets import build_secret_store
from o2cloud.service import O2CloudService

_LIVE_ENABLED = os.environ.get("O2CLOUD_LIVE") == "1"


@pytest.mark.live
@pytest.mark.skipif(not _LIVE_ENABLED, reason="set O2CLOUD_LIVE=1 to run live smoke tests")
def test_live_readonly_smoke() -> None:
    """Verify session auth, storage quota, and root listing against live SAPI."""
    config = load_config(DEFAULT_PROFILE)
    secrets = build_secret_store(DEFAULT_PROFILE, config)
    svc = O2CloudService(config, secrets)
    try:
        account = svc.whoami()
        quota = svc.storage_quota()
        entries = svc.list_dir("/", detail=False)
    finally:
        svc.close()

    assert account is not None
    assert quota.total_bytes >= 0
    assert isinstance(entries, list)
