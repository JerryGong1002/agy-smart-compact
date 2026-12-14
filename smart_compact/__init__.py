"""Lazy public API. The per-invocation fast path does not need the archive engine."""

from importlib import import_module

__version__ = "0.4.1"

__all__ = [
    "CARRIER_VALUES",
    "COMPLETENESS_VALUES",
    "REDACTION_VALUES",
    "BRANCH_STATES",
    "PAIRING_STATES",
    "SIDE_FILE_AMBIGUOUS",
    "SmartCompactError",
    "SourceConcurrentMutationError",
    "PackageUnsealedError",
    "AuthCapabilityMismatchError",
    "PackageAlreadySealedError",
    "BudgetExceededError",
    "AttachmentRecord",
    "ArchivedRecord",
    "redact_secrets",
    "parse_session_logs",
    "CAPABILITY_PLACEHOLDER",
    "generate_handoff_credentials",
    "compute_manifest_sha256",
    "seal_package",
    "verify_and_open_package",
    "export_ledger_with_capability",
]


def __getattr__(name):
    if name not in __all__:
        raise AttributeError(name)
    if name == "parse_session_logs":
        module = "transcript_parser"
    elif name in ("CAPABILITY_PLACEHOLDER", "generate_handoff_credentials",
                  "compute_manifest_sha256", "seal_package", "verify_and_open_package",
                  "export_ledger_with_capability"):
        module = "package_seal"
    else:
        module = "models"
    value = getattr(import_module("." + module, __name__), name)
    globals()[name] = value
    return value
