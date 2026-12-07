"""Error and image issue codes (single registry)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from .enums import ErrorClass, FixAction, RetryClass


class ErrorCode(StrEnum):
    """Every machine-readable error code in v1.0.0."""

    # --- adapter ---
    ACCOUNT_PERMISSION_DENIED = "ACCOUNT_PERMISSION_DENIED"

    API_REJECTED_PARTIAL = "API_REJECTED_PARTIAL"

    # --- ai (SI10) ---
    AI_CREDIT_EXHAUSTED = "AI_CREDIT_EXHAUSTED"

    AI_PROVIDER_KEY_INVALID = "AI_PROVIDER_KEY_INVALID"

    AUTH_EXPIRED = "AUTH_EXPIRED"

    # --- rules ---
    BANNED_TERM = "BANNED_TERM"

    # --- api ---
    BATCH_TOO_LARGE = "BATCH_TOO_LARGE"

    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"

    BULK_APPROVE_REQUIRES_VALIDATED = "BULK_APPROVE_REQUIRES_VALIDATED"

    # --- rules ---
    BYTE_BUDGET_EXCEEDED = "BYTE_BUDGET_EXCEEDED"

    CATEGORY_MISMATCH = "CATEGORY_MISMATCH"

    # --- adapter ---
    CATEGORY_NOT_MAPPED = "CATEGORY_NOT_MAPPED"

    # --- health (3.0.0, V2) ---
    CONTENT_DRIFT = "CONTENT_DRIFT"

    COMPLIANCE_DECLARATION_MISSING = "COMPLIANCE_DECLARATION_MISSING"

    # --- facts ---
    CRITICAL_FACT_MISSING = "CRITICAL_FACT_MISSING"

    # --- rules ---
    CROSS_FIELD_MISMATCH = "CROSS_FIELD_MISMATCH"

    # --- schema ---
    DUPLICATE_SKU_IN_FILE = "DUPLICATE_SKU_IN_FILE"

    # --- api ---
    DUPLICATE_SUBMISSION_BLOCKED = "DUPLICATE_SUBMISSION_BLOCKED"

    FACTS_CHANGED_SINCE_APPROVAL = "FACTS_CHANGED_SINCE_APPROVAL"

    # --- facts ---
    FACT_LEVEL_INVALID = "FACT_LEVEL_INVALID"

    FACT_MISMATCH = "FACT_MISMATCH"

    FACT_NEEDS_CONFIRMATION = "FACT_NEEDS_CONFIRMATION"

    FACT_SOURCE_FORBIDDEN = "FACT_SOURCE_FORBIDDEN"

    # --- rules ---
    FIELD_TOO_LONG = "FIELD_TOO_LONG"

    FIELD_TOO_SHORT = "FIELD_TOO_SHORT"

    # --- health (3.0.0, V2) ---
    FIX_VERIFY_FAILED = "FIX_VERIFY_FAILED"

    # --- summary ---
    GENERATION_FAILED = "GENERATION_FAILED"

    # --- schema ---
    HEADER_DUPLICATE_COLUMN = "HEADER_DUPLICATE_COLUMN"

    HEADER_MISSING_COLUMN = "HEADER_MISSING_COLUMN"

    HEADER_UNKNOWN_COLUMN = "HEADER_UNKNOWN_COLUMN"

    # --- health (3.0.0, V2) ---
    HEALTH_CONTENT_WEAK = "HEALTH_CONTENT_WEAK"

    HEALTH_SCORE_DROP = "HEALTH_SCORE_DROP"

    # --- adapter ---
    IDENTIFIER_DUPLICATE = "IDENTIFIER_DUPLICATE"

    IDENTIFIER_INVALID = "IDENTIFIER_INVALID"

    IDENTIFIER_MISSING = "IDENTIFIER_MISSING"

    # --- vision ---
    IMAGE_NON_COMPLIANT = "IMAGE_NON_COMPLIANT"

    # --- summary ---
    IMPORT_FAILED = "IMPORT_FAILED"

    # --- api ---
    IDEMPOTENCY_KEY_REUSED = "IDEMPOTENCY_KEY_REUSED"

    # --- system ---
    INTERNAL_ERROR = "INTERNAL_ERROR"

    # --- api ---
    INVALID_STATUS_TRANSITION = "INVALID_STATUS_TRANSITION"

    # --- system ---
    JOB_TIMEOUT = "JOB_TIMEOUT"

    # --- ai ---
    JSON_INVALID = "JSON_INVALID"

    # --- rules ---
    KEYWORD_DUPLICATE = "KEYWORD_DUPLICATE"

    # --- api ---
    LAST_OWNER_REQUIRED = "LAST_OWNER_REQUIRED"

    # --- api ---
    LISTING_ARCHIVED = "LISTING_ARCHIVED"

    LISTING_BUSY = "LISTING_BUSY"

    LISTING_PAUSED = "LISTING_PAUSED"

    # --- health (3.0.0, V2) ---
    LISTING_NOT_BUYABLE = "LISTING_NOT_BUYABLE"

    LISTING_NOT_IN_KUINN = "LISTING_NOT_IN_KUINN"

    LISTING_SUPPRESSED = "LISTING_SUPPRESSED"

    # --- api ---

    MAKER_CHECKER_VIOLATION = "MAKER_CHECKER_VIOLATION"

    # --- adapter ---
    MARKETPLACE_UNAVAILABLE = "MARKETPLACE_UNAVAILABLE"

    MARKETPLACE_UNCONFIRMED = "MARKETPLACE_UNCONFIRMED"

    MARKETPLACE_UNKNOWN_ERROR = "MARKETPLACE_UNKNOWN_ERROR"

    # --- api ---
    MARKETPLACE_ACCOUNT_CONFLICT = "MARKETPLACE_ACCOUNT_CONFLICT"

    METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"

    # --- rules ---
    MISSING_ATTRIBUTE = "MISSING_ATTRIBUTE"

    # --- api (2.0.0, DPP-1, ADR-0021) ---
    MFA_ENROLLMENT_REQUIRED = "MFA_ENROLLMENT_REQUIRED"

    MFA_STEP_UP_REQUIRED = "MFA_STEP_UP_REQUIRED"

    # --- ai ---
    MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"

    # --- api ---
    NOT_FOUND = "NOT_FOUND"

    NOT_IMPLEMENTED = "NOT_IMPLEMENTED"

    OAUTH_STATE_INVALID = "OAUTH_STATE_INVALID"

    PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"

    PERMISSION_DENIED = "PERMISSION_DENIED"

    # --- rules ---
    PATTERN_MISMATCH = "PATTERN_MISMATCH"

    # --- facts ---
    PRICE_ABOVE_MRP = "PRICE_ABOVE_MRP"

    # --- summary ---
    PUBLISH_FAILED = "PUBLISH_FAILED"

    # --- adapter ---
    RATE_LIMITED = "RATE_LIMITED"

    # --- schema ---
    REQUIRED_FIELD_MISSING = "REQUIRED_FIELD_MISSING"

    # --- system ---
    RETRY_EXHAUSTED = "RETRY_EXHAUSTED"

    # --- schema ---
    SCHEMA_INVALID = "SCHEMA_INVALID"

    # --- adapter ---
    SELLER_SKU_CONFLICT = "SELLER_SKU_CONFLICT"

    SKU_CONFLICT = "SKU_CONFLICT"

    # --- api ---
    STALE_VERSION = "STALE_VERSION"

    # --- api ---
    SUBMISSION_ATTEMPTS_EXHAUSTED = "SUBMISSION_ATTEMPTS_EXHAUSTED"

    SUBMISSION_IN_FLIGHT = "SUBMISSION_IN_FLIGHT"

    # --- adapter ---
    SUBMISSION_NOT_APPLIED = "SUBMISSION_NOT_APPLIED"

    # --- ai ---
    # --- api (SI10) ---
    TENANT_SUSPENDED = "TENANT_SUSPENDED"

    TIMEOUT = "TIMEOUT"

    TOKEN_LIMIT = "TOKEN_LIMIT"  # noqa: S105 - an error code name, not a credential

    # --- api ---
    UNAUTHENTICATED = "UNAUTHENTICATED"

    # --- facts ---
    UNKNOWN_FACT_KEY = "UNKNOWN_FACT_KEY"

    # --- rules ---
    UNSUPPORTED_CLAIM = "UNSUPPORTED_CLAIM"

    # --- summary ---
    VALIDATION_FAILED = "VALIDATION_FAILED"

    # --- rules ---
    VALUE_NOT_ALLOWED = "VALUE_NOT_ALLOWED"

    # --- facts ---
    VARIANT_MATRIX_INCOMPLETE = "VARIANT_MATRIX_INCOMPLETE"

    # --- adapter ---
    VARIATION_INVALID = "VARIATION_INVALID"


class ImageIssueCode(StrEnum):
    BACKGROUND_OFF = "BACKGROUND_OFF"
    RESOLUTION_LOW = "RESOLUTION_LOW"
    TEXT_DETECTED = "TEXT_DETECTED"
    WATERMARK = "WATERMARK"
    FILL_RATIO_LOW = "FILL_RATIO_LOW"
    WRONG_ASPECT = "WRONG_ASPECT"
    FORMAT_UNSUPPORTED = "FORMAT_UNSUPPORTED"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    CORRUPT = "CORRUPT"
    LOGO_PROHIBITED = "LOGO_PROHIBITED"


@dataclass(frozen=True, slots=True)
class CodeMeta:
    error_class: ErrorClass | None
    retry_class: RetryClass
    fix_action: FixAction | None = None


def _meta() -> dict[ErrorCode, CodeMeta]:
    raw: dict[
        ErrorCode,
        CodeMeta | tuple[ErrorClass | None, RetryClass, FixAction | None],
    ] = {
        ErrorCode.ACCOUNT_PERMISSION_DENIED: CodeMeta(
            ErrorClass.ACCOUNT_PERMISSION, RetryClass.USER_ACTION
        ),
        ErrorCode.API_REJECTED_PARTIAL: CodeMeta(ErrorClass.UNKNOWN, RetryClass.USER_ACTION),
        ErrorCode.AI_CREDIT_EXHAUSTED: CodeMeta(None, RetryClass.SYSTEM_FAILURE),
        ErrorCode.AI_PROVIDER_KEY_INVALID: CodeMeta(None, RetryClass.SYSTEM_FAILURE),
        ErrorCode.AUTH_EXPIRED: CodeMeta(ErrorClass.ACCOUNT_PERMISSION, RetryClass.USER_ACTION),
        ErrorCode.BANNED_TERM: CodeMeta(ErrorClass.CONTENT_ERROR, RetryClass.AI_CORRECT),
        ErrorCode.BATCH_TOO_LARGE: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.BUDGET_EXCEEDED: CodeMeta(None, RetryClass.SYSTEM_FAILURE),
        ErrorCode.BULK_APPROVE_REQUIRES_VALIDATED: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.BYTE_BUDGET_EXCEEDED: CodeMeta(ErrorClass.CONTENT_ERROR, RetryClass.AI_CORRECT),
        ErrorCode.CATEGORY_MISMATCH: CodeMeta(ErrorClass.CATEGORY_MISMATCH, RetryClass.USER_ACTION),
        ErrorCode.CATEGORY_NOT_MAPPED: CodeMeta(None, RetryClass.SYSTEM_FAILURE),
        ErrorCode.CONTENT_DRIFT: CodeMeta(ErrorClass.CONTENT_ERROR, RetryClass.AI_CORRECT),
        ErrorCode.COMPLIANCE_DECLARATION_MISSING: CodeMeta(
            ErrorClass.COMPLIANCE_ERROR, RetryClass.USER_ACTION
        ),
        ErrorCode.CRITICAL_FACT_MISSING: CodeMeta(ErrorClass.MISSING_DATA, RetryClass.USER_ACTION),
        ErrorCode.CROSS_FIELD_MISMATCH: CodeMeta(ErrorClass.INVALID_VALUE, RetryClass.USER_ACTION),
        ErrorCode.DUPLICATE_SKU_IN_FILE: CodeMeta(
            ErrorClass.IDENTIFIER_ERROR, RetryClass.USER_ACTION
        ),
        ErrorCode.DUPLICATE_SUBMISSION_BLOCKED: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.FACTS_CHANGED_SINCE_APPROVAL: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.FACT_LEVEL_INVALID: CodeMeta(ErrorClass.INVALID_VALUE, RetryClass.USER_ACTION),
        ErrorCode.FACT_MISMATCH: CodeMeta(ErrorClass.INVALID_VALUE, RetryClass.AI_CORRECT),
        ErrorCode.FACT_NEEDS_CONFIRMATION: CodeMeta(
            ErrorClass.MISSING_DATA, RetryClass.USER_ACTION
        ),
        ErrorCode.FACT_SOURCE_FORBIDDEN: CodeMeta(ErrorClass.INVALID_VALUE, RetryClass.USER_ACTION),
        ErrorCode.FIELD_TOO_LONG: CodeMeta(ErrorClass.CONTENT_ERROR, RetryClass.AI_CORRECT),
        ErrorCode.FIELD_TOO_SHORT: CodeMeta(ErrorClass.CONTENT_ERROR, RetryClass.AI_CORRECT),
        ErrorCode.FIX_VERIFY_FAILED: CodeMeta(
            ErrorClass.MARKETPLACE_TECHNICAL, RetryClass.AI_CORRECT
        ),
        ErrorCode.GENERATION_FAILED: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.HEADER_DUPLICATE_COLUMN: CodeMeta(
            ErrorClass.INVALID_VALUE, RetryClass.USER_ACTION
        ),
        ErrorCode.HEADER_MISSING_COLUMN: CodeMeta(ErrorClass.MISSING_DATA, RetryClass.USER_ACTION),
        ErrorCode.HEADER_UNKNOWN_COLUMN: CodeMeta(ErrorClass.INVALID_VALUE, RetryClass.USER_ACTION),
        ErrorCode.HEALTH_CONTENT_WEAK: CodeMeta(ErrorClass.CONTENT_ERROR, RetryClass.AI_CORRECT),
        ErrorCode.HEALTH_SCORE_DROP: CodeMeta(ErrorClass.CONTENT_ERROR, RetryClass.AI_CORRECT),
        ErrorCode.IDENTIFIER_DUPLICATE: CodeMeta(
            ErrorClass.IDENTIFIER_ERROR, RetryClass.USER_ACTION
        ),
        ErrorCode.IDENTIFIER_INVALID: CodeMeta(ErrorClass.IDENTIFIER_ERROR, RetryClass.USER_ACTION),
        ErrorCode.IDENTIFIER_MISSING: CodeMeta(ErrorClass.IDENTIFIER_ERROR, RetryClass.USER_ACTION),
        ErrorCode.IDEMPOTENCY_KEY_REUSED: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.IMAGE_NON_COMPLIANT: CodeMeta(ErrorClass.MEDIA_ERROR, RetryClass.USER_ACTION),
        ErrorCode.IMPORT_FAILED: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.INTERNAL_ERROR: CodeMeta(None, RetryClass.SYSTEM_FAILURE),
        ErrorCode.INVALID_STATUS_TRANSITION: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.JOB_TIMEOUT: CodeMeta(None, RetryClass.SYSTEM_FAILURE),
        ErrorCode.JSON_INVALID: CodeMeta(None, RetryClass.AUTO_RETRY),
        ErrorCode.KEYWORD_DUPLICATE: (
            ErrorClass.CONTENT_ERROR,
            RetryClass.AI_CORRECT,
            FixAction.REFORMAT,
        ),
        ErrorCode.LAST_OWNER_REQUIRED: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.LISTING_ARCHIVED: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.LISTING_BUSY: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.LISTING_NOT_BUYABLE: CodeMeta(ErrorClass.COMPLIANCE_ERROR, RetryClass.AI_CORRECT),
        ErrorCode.LISTING_NOT_IN_KUINN: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.LISTING_PAUSED: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.LISTING_SUPPRESSED: CodeMeta(ErrorClass.COMPLIANCE_ERROR, RetryClass.AI_CORRECT),
        ErrorCode.MAKER_CHECKER_VIOLATION: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.MARKETPLACE_ACCOUNT_CONFLICT: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.MARKETPLACE_UNAVAILABLE: CodeMeta(
            ErrorClass.MARKETPLACE_TECHNICAL, RetryClass.AUTO_RETRY
        ),
        ErrorCode.MARKETPLACE_UNCONFIRMED: CodeMeta(
            ErrorClass.MARKETPLACE_TECHNICAL, RetryClass.AUTO_RETRY
        ),
        ErrorCode.MARKETPLACE_UNKNOWN_ERROR: CodeMeta(ErrorClass.UNKNOWN, RetryClass.USER_ACTION),
        ErrorCode.METHOD_NOT_ALLOWED: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.MFA_ENROLLMENT_REQUIRED: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.MFA_STEP_UP_REQUIRED: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.MISSING_ATTRIBUTE: CodeMeta(ErrorClass.MISSING_DATA, RetryClass.USER_ACTION),
        ErrorCode.MODEL_UNAVAILABLE: CodeMeta(None, RetryClass.AUTO_RETRY),
        ErrorCode.NOT_FOUND: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.NOT_IMPLEMENTED: CodeMeta(None, RetryClass.SYSTEM_FAILURE),
        ErrorCode.OAUTH_STATE_INVALID: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.PAYLOAD_TOO_LARGE: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.PERMISSION_DENIED: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.PATTERN_MISMATCH: CodeMeta(ErrorClass.CONTENT_ERROR, RetryClass.AI_CORRECT),
        ErrorCode.PRICE_ABOVE_MRP: CodeMeta(ErrorClass.INVALID_VALUE, RetryClass.USER_ACTION),
        ErrorCode.PUBLISH_FAILED: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.RATE_LIMITED: CodeMeta(ErrorClass.MARKETPLACE_TECHNICAL, RetryClass.AUTO_RETRY),
        ErrorCode.REQUIRED_FIELD_MISSING: CodeMeta(ErrorClass.MISSING_DATA, RetryClass.USER_ACTION),
        ErrorCode.RETRY_EXHAUSTED: CodeMeta(None, RetryClass.SYSTEM_FAILURE),
        ErrorCode.SCHEMA_INVALID: CodeMeta(ErrorClass.CONTENT_ERROR, RetryClass.AI_CORRECT),
        ErrorCode.SELLER_SKU_CONFLICT: CodeMeta(
            ErrorClass.IDENTIFIER_ERROR, RetryClass.USER_ACTION
        ),
        ErrorCode.SKU_CONFLICT: CodeMeta(ErrorClass.IDENTIFIER_ERROR, RetryClass.USER_ACTION),
        ErrorCode.STALE_VERSION: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.SUBMISSION_ATTEMPTS_EXHAUSTED: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.SUBMISSION_IN_FLIGHT: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.SUBMISSION_NOT_APPLIED: CodeMeta(
            ErrorClass.MARKETPLACE_TECHNICAL, RetryClass.AUTO_RETRY
        ),
        ErrorCode.TENANT_SUSPENDED: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.TIMEOUT: CodeMeta(None, RetryClass.AUTO_RETRY),
        ErrorCode.TOKEN_LIMIT: CodeMeta(None, RetryClass.AUTO_RETRY),
        ErrorCode.UNAUTHENTICATED: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.UNKNOWN_FACT_KEY: CodeMeta(ErrorClass.INVALID_VALUE, RetryClass.USER_ACTION),
        ErrorCode.UNSUPPORTED_CLAIM: CodeMeta(ErrorClass.CONTENT_ERROR, RetryClass.AI_CORRECT),
        ErrorCode.VALIDATION_FAILED: CodeMeta(None, RetryClass.USER_ACTION),
        ErrorCode.VALUE_NOT_ALLOWED: CodeMeta(ErrorClass.INVALID_VALUE, RetryClass.USER_ACTION),
        ErrorCode.VARIANT_MATRIX_INCOMPLETE: CodeMeta(
            ErrorClass.VARIATION_ERROR, RetryClass.USER_ACTION
        ),
        ErrorCode.VARIATION_INVALID: (
            ErrorClass.VARIATION_ERROR,
            RetryClass.USER_ACTION,
            FixAction.REBUILD_VARIATION,
        ),
    }
    out: dict[ErrorCode, CodeMeta] = {}
    for code, item in raw.items():
        if isinstance(item, CodeMeta):
            out[code] = item
        else:
            ec, rc, fa = item
            out[code] = CodeMeta(ec, rc, fa)
    return out


ERROR_CODE_META: Mapping[ErrorCode, CodeMeta] = MappingProxyType(_meta())
