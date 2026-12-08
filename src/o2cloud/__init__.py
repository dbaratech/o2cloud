"""o2cloud — scriptable, agent-friendly CLI and Python SDK for O2 Cloud.

O2 Cloud is the personal-cloud storage service of O2 / Telefónica España
(``cloud.o2online.es``). Its backend is **Funambol OneMediaHub**, reached through
the SAPI namespace at ``https://cloud.o2online.es/sapi/``.
"""

from __future__ import annotations

__version__ = "0.6.0"

from .errors import (  # noqa: E402
    AuthError,
    ConflictError,
    NetworkError,
    NotFoundError,
    O2CloudError,
    PartialBatchError,
    QuotaError,
    RateLimitedError,
    ServerError,
    UsageError,
)
from .sdk import O2CloudClient  # noqa: E402

__all__ = [
    "__version__",
    "O2CloudClient",
    "O2CloudError",
    "UsageError",
    "AuthError",
    "NotFoundError",
    "ConflictError",
    "NetworkError",
    "RateLimitedError",
    "QuotaError",
    "ServerError",
    "PartialBatchError",
]
