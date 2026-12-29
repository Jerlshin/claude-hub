"""Structured typed error hierarchy for Claude Hub."""

from __future__ import annotations

from typing import Any


class ClaudeHubError(RuntimeError):
    """Base error for all Claude Hub domain failures."""

    code: str = "CLAUDE_HUB_ERROR"
    recoverable: bool = False

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        recoverable: bool | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        if recoverable is not None:
            self.recoverable = recoverable
        self.details: dict[str, Any] = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": self.code,
            "message": str(self),
            "recoverable": self.recoverable,
            "details": self.details,
        }


class ConfigurationError(ClaudeHubError):
    code = "CONFIG_ERROR"


class AuthenticationError(ClaudeHubError):
    code = "AUTH_ERROR"


class TokenFormatError(AuthenticationError, ValueError):
    code = "TOKEN_FORMAT_ERROR"


class CredentialRevokedError(AuthenticationError):
    code = "CREDENTIAL_REVOKED"


class CredentialExpiredError(AuthenticationError):
    code = "CREDENTIAL_EXPIRED"


class CredentialContaminationError(AuthenticationError, ValueError):
    code = "CREDENTIAL_CONTAMINATION"


class QuotaError(ClaudeHubError):
    code = "QUOTA_ERROR"
    recoverable = True


class NoEligibleAccountError(QuotaError):
    code = "NO_ELIGIBLE_ACCOUNT"
    recoverable = True


class RoutingError(ClaudeHubError):
    code = "ROUTING_ERROR"


class RouterUnavailableError(RoutingError):
    code = "ROUTER_UNAVAILABLE"
    recoverable = True


class RouteSwitchError(RoutingError):
    code = "ROUTE_SWITCH_ERROR"


class AmbiguousAcceptanceError(RoutingError):
    """Raised when an upstream POST may have been accepted before connection loss."""

    code = "AMBIGUOUS_ACCEPTANCE"
    recoverable = False


class ModelCapabilityError(ClaudeHubError):
    code = "MODEL_INELIGIBLE"
    recoverable = True


class StorageError(ClaudeHubError):
    code = "STORAGE_ERROR"


class SchemaVersionError(StorageError):
    code = "SCHEMA_VERSION_ERROR"


class DatabaseBusyError(StorageError):
    code = "DATABASE_BUSY"
    recoverable = True


class SyncError(ClaudeHubError):
    code = "SYNC_ERROR"


class SyncCryptoError(SyncError):
    code = "SYNC_CRYPTO_ERROR"


class SyncConflictError(SyncError):
    code = "SYNC_CONFLICT"
    recoverable = True


class SyncFirewallError(SyncError):
    """Raised if sensitive credentials or machine-local fields attempt to cross sync."""

    code = "SYNC_FIREWALL_VIOLATION"


class CloudSyncError(SyncError):
    """Raised on Cloudflare Durable Object coordinator communication or enrollment errors."""

    code = "CLOUD_SYNC_ERROR"
    recoverable = True
