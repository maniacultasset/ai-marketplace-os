"""The audit registry (DATABASE.md §5.2 audit_log: "a CI test checks every audited entity has an
allow-list entry"). `AUDITED_ENTITIES` is the one cross-step list of `audit_log.entity_type`
values the code writes; each step that audits a new entity adds it here, and the database's
`audit_allowlist(entity_type)` (revision 0004_integrity; 0014 adds `product_type_definition`, 0017 `invitation`, 0022 `listing_repair`, 0024 `marketplace_error_proposal`, 0042 `evaluation_checks`, 0046 `marketplace_capabilities`, 0051 `fee_table`) must
answer for every member."""

from __future__ import annotations

from typing import Final

AUDITED_ENTITIES: Final[frozenset[str]] = frozenset(
    {
        "brand_document",
        "brand_profile",
        "business_party",
        "category_template",
        # 0042 (V2): the `checks load` CLI audits each promotion (Ashish's M1-04 loader)
        "evaluation_checks",
        # 0051 (V2 Week 4): a brand's fee-table save (pair, version, rules digest; never the rules)
        "fee_table",
        "image",
        "image_candidate",
        "invitation",
        "job_run",
        "listing",
        "listing_issue",
        "listing_repair",
        "marketplace_account",
        # 0046 (V2 v1.1): the `capabilities load` CLI audits each promotion
        "marketplace_capabilities",
        "marketplace_error_map",
        "marketplace_error_proposal",
        "membership",
        "product",
        "product_type_definition",
        "rules",
        "tenant",
        "user",
    }
)
