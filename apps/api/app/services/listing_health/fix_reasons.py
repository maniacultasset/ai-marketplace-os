"""The seller's words for the reasons of a fix's safety checks (DOC 2.13: "couldn't fix this
safely" and why). Pure: no I/O.

The stored reasons (`fix_events.validation`) name check ids, issue keys and field paths, and the
engine reads them in a retry (`failed_rounds`), so they never change. `seller_reasons` words them
when the fix history is read, and for the message of the job that drops the fix:

- a check id by its topic (`CHECK_NAMES`; the definitions' names state a pass or name other ids);
- an issue key by its recommendation in the round's stored report, else by its check's topic;
- a field path by its label (`field_name`);
- a rule's or the marketplace's own message as it is, when it holds no code; the Amazon format
  check's messages (`schema_check`) without the word "schema" or a rule's keyword.

A shape this module does not know, or a message with a code in it, reads as one general sentence
(`_GENERAL`), never as the raw text. `seller_reasons` is total: a stored value of any shape gives
sentences, never an exception, so an odd round cannot break the history read or the job that drops
a fix.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

from mkos_schemas.paths import is_valid_field_path

from app.services.auto_fix.text import field_label

__all__ = ["CHECK_NAMES", "field_name", "seller_reasons"]

# topics, not outcomes: "No stuffing" beside a failed check would read as a pass. The same words as
# the Health page's own list (the web's `HEALTH_CHECK_NAME`), so the seller finds the check there.
CHECK_NAMES: Final[Mapping[str, str]] = {
    "T01": "Product type in the title",
    "T02": "Main keyword in the title",
    "T03": "Key details in the title",
    "T04": "Shopper search words in the title",
    "T05": "How the title reads",
    "T06": "Title claims",
    "T07": "Title length",
    "T08": "Repeated words and selling point in the title",
    "S01": "What the product is and who it is for",
    "S02": "Key details in the description",
    "S03": "Benefits in the description",
    "S04": "Uses and buying questions",
    "S05": "How the description reads",
    "S06": "Keyword use in the description",
    "S07": "Description accuracy",
    "A01": "Required attributes",
    "A02": "Recommended attributes",
    "A03": "Attribute values and format",
    "A04": "Attributes against your product facts",
    "A05": "Title, description and attributes compared",
    "A06": "Category and product type",
    "A07": "Size and colour variants",
    "A08": "Barcode or exemption",
    "K01": "Main keywords in the title and bullets",
    "K02": "Material, fit and style keywords",
    "K03": "Words shoppers search with",
    "K04": "Keywords for the wrong product",
    "K05": "Keyword repetition",
    "K06": "Backend search terms",
    "C01": "Live and buyable",
    "C02": "Marketplace errors",
    "C03": "Rule violations",
    "C04": "Category and brand approval",
    "C05": "Marketplace format",
}

_NO_FORMAT_RULES: Final = (
    "Kuinn did not have the marketplace's format rules, so it could not check them."
)
_NOT_TESTED: Final = "The marketplace did not test this fix."
_TEST_FAILED: Final = "The marketplace test could not run."
# the fixed sentences the checks store (`health_fix_job`, `fix_checks`, `fix_market`,
# `adapters.base`), as the seller reads them
_FIXED: Final[Mapping[str, str]] = {
    s: worded or s
    for s, worded in {
        "Kuinn had no safe change to offer. Edit the text yourself in Review, or add the missing"
        " product details and scan again.": None,
        # stored by fixes before the line above
        "Kuinn found nothing to change.": (
            "Kuinn had no safe change to offer. Edit the text yourself in Review, or add the missing"
            " product details and scan again."
        ),
        "Kuinn's rewrite did not keep to the fields and text it was asked to fix.": None,
        "Kuinn's rewrite is over a field's length or count limit.": (
            "Kuinn's new text was too long, or had too many items, for one field."
        ),
        "Kuinn proposed the same changes as a round that already failed.": (
            "Kuinn wrote the same change as an earlier try that did not pass."
        ),
        "Kuinn could not score the fixed listing.": None,
        "The marketplace check could not run.": None,
        "This listing is not linked to a seller account yet.": None,
        "The marketplace's own check is not switched on yet.": None,
        "Publishing to this marketplace is paused, so its own check is not asked.": None,
        "The marketplace's own check is paused for this seller account until our team has looked"
        " at it.": None,
        "This marketplace has no validation dry run; the version is not marketplace-validated.": (
            _NOT_TESTED
        ),
        "The marketplace's validation dry run is not available; the version is not"
        " marketplace-validated.": _NOT_TESTED,
        "The marketplace's validation dry run could not run.": _TEST_FAILED,
        "The marketplace's validation dry run refused this version.": (
            "The marketplace test did not accept the new text."
        ),
        "The marketplace's validation dry run gave an answer Kuinn could not read.": (
            "Kuinn could not read the marketplace's answer."
        ),
        "The marketplace answered the validation dry run as if it had stored the listing; the"
        " account is paused for review.": (
            "The marketplace gave an unexpected answer, so this account is paused for review."
        ),
        "No stored product schema was loaded, so the version was not checked against it.": (
            _NO_FORMAT_RULES
        ),
        "The version could not be mapped for this marketplace.": (
            "Kuinn could not prepare this listing for the marketplace."
        ),
        "The seller SKU cannot be sent to the marketplace.": (
            "The marketplace cannot take this product's SKU."
        ),
    }.items()
}
_GENERAL: Final[Mapping[str, str]] = {
    "deterministic": "The new text did not pass Kuinn's rules and facts check.",
    "marketplace": "The new text did not pass the marketplace check.",
    "rescore": "Kuinn could not confirm that the fix helped.",
    "regression": "Kuinn could not confirm that the rest of the listing stayed as good.",
}
_GENERAL_OTHER: Final = "This check did not pass."
_GENERAL_PASSED: Final = "This check passed, with a note."

_KEY: Final = r"(?P<key>[a-z0-9_.:-]{1,120})"
_PRE_EXISTING: Final = "Already on the listing, not changed by this fix: "
_UNMEASURED: Final = re.compile(
    _KEY + r": (?P<ids>[A-Z]\d\d(?:, [A-Z]\d\d)*) could not be measured again,"
    r" so the fix is not verified\."
)
_ISSUE: Final = (
    (
        re.compile(
            _KEY + r": (?:the issue is still there|the fix did not resolve or improve the issue)\."
        ),
        "The fix did not solve this: ",
    ),
    (re.compile(_KEY + r": a new [a-z]+ issue\."), "A new problem showed up after the fix: "),
    (
        re.compile(_KEY + r": an issue the fix did not target got worse \([a-z]+\)\."),
        "This got worse after the fix: ",
    ),
    # a rollback's (`fix_checks.rollback_checks`): recorded, not refused
    (
        re.compile(_KEY + r": the earlier text had this [a-z]+ issue\."),
        "The earlier text has this problem: ",
    ),
)
_LOWER: Final = re.compile(
    r"The health score goes down from (?P<old>\d{1,3}(?:\.\d+)?) to (?P<new>\d{1,3}(?:\.\d+)?)\."
)
_NOT_AGAIN: Final = re.compile(
    r"(?P<ids>[A-Z]\d\d(?:, [A-Z]\d\d)*) could not be measured on the earlier text\."
)
_HAD_GATE: Final = re.compile(r"(?P<id>[A-Z]\d\d): the earlier text failed this hard gate\.")
_DROP: Final = re.compile(r"(?P<id>[A-Z]\d\d) dropped by (?P<n>\d{1,3}) points\.")
_GATE: Final = re.compile(r"(?P<id>[A-Z]\d\d): a new hard gate\.")
_CLAIM: Final = re.compile(
    r"the fix states a (?P<fact>[a-z0-9_]{1,64}) the product's facts do not back\."
)
_KEPT: Final = "a field the fix had to keep changed."
_CRITICAL: Final = "the fix changed a critical product fact."

_IDS: Final = "|".join(CHECK_NAMES)
# what a seller must never read: a check id, an issue key, a field path, a key or code with an
# underscore, a long number (a marketplace's error code)
_RAW: Final = re.compile(
    rf"\b(?:{_IDS})\b|\b[a-z]\d\d:\w|\b\w*_\w*\b|\b\d{{5,}}\b"
    r"|\b(?:content|attributes|keywords|facts|variants|images|brand)[.\[]\w"
)
_SCHEMA_TAIL: Final = re.compile(r"\s*Schema \S+ version \S+$")
_AMAZON: Final = re.compile(r"Amazon (?P<key>\w+)(?: \((?P<title>[^()]+)\))?: (?P<rule>.+)")
# the `schema_check` messages that name the schema itself
_SCHEMA_RULE: Final = "breaks the Amazon schema rule "
_SCHEMA_UNUSABLE: Final = re.compile(r"The stored Amazon schema for \S+ could not be used \(.*")
_SCHEMA_MORE: Final = re.compile(r"(?P<n>\d+) more schema errors\.")
_SCHEMA_WORD: Final = re.compile(r"\bschemas?\b", re.IGNORECASE)
_MARKETPLACE_TEXT: Final = " Marketplace message: "
_MAX: Final = 300


def _first_upper(text: str) -> str:
    return text[:1].upper() + text[1:]


def field_name(path: str) -> str | None:
    """A field path in words ("content.bullets[1]" -> "Bullet point 2"), or None."""
    if path == "listing":
        return "This listing"
    if not is_valid_field_path(path):
        return None
    if path == "content.bullets":
        return "Bullet points"
    if path == "attributes":
        return "Product attributes"
    if path.startswith("keywords."):
        return _first_upper(field_label(path.split("[", 1)[0]))
    if path.startswith("images["):
        return f"Image {int(path[len('images[') : -1]) + 1}"
    if path.startswith("variants"):
        _, _, fact = path.partition("].")
        return field_name(fact) if fact else "Product variants"
    if path.startswith(("facts.", "brand.")):
        return _first_upper(path.split(".", 1)[1].replace("_", " "))
    if path.startswith(("content.", "attributes.")):
        return _first_upper(field_label(path))
    return None


def _sentence(text: str) -> str | None:
    """A message as a sentence, or None when it is empty or holds a code."""
    one = _first_upper(" ".join(text.split()))
    if not one or _RAW.search(one):
        return None
    if len(one) > _MAX:
        one = one[: _MAX - 1].rstrip() + "…"
    return one if one[-1] in ".!?…" else f"{one}."


def _message(text: str, path: str = "", name: str | None = None) -> str | None:
    """A rule's or the marketplace's own message in plain words, after its field's `name`, or
    None. The marketplace's raw text after Kuinn's summary and the schema version are left out;
    the field's own key is worded. A schema message names its own field; any other text about a
    schema is None."""
    text = _SCHEMA_TAIL.sub("", text.partition(_MARKETPLACE_TEXT)[0])
    if _SCHEMA_UNUSABLE.fullmatch(text):
        return _NO_FORMAT_RULES
    more = _SCHEMA_MORE.fullmatch(text)
    if more is not None:  # errors, not fields: one field can have several
        return f"{more['n']} more problem{'' if more['n'] == '1' else 's'} with Amazon's format."
    schema = _AMAZON.fullmatch(text)
    if schema is not None:
        whole = schema["key"] == "listing"  # an error on no one attribute
        key = "this listing" if whole else schema["key"].replace("_", " ")
        subject, rule = schema["title"] or key, schema["rule"]
        if rule.startswith(_SCHEMA_RULE):
            what = "these details" if whole else "this value"
            return _sentence(f"{subject}: Amazon does not accept {what}")
        return _sentence(f"{subject}: {rule}" if rule.startswith("the ") else f"{subject} {rule}")
    if _SCHEMA_WORD.search(text):
        return None
    key = path.rsplit(".", 1)[-1]
    if "_" in key:
        text = re.sub(rf"\b{re.escape(key)}\b", key.replace("_", " "), text)
    said = _sentence(text)
    return said if said is None or name is None else f"{name}: {said}"


def _recommendations(report: object) -> dict[str, str]:
    """issue key -> its recommendation, from a round's stored re-score report."""
    issues = report.get("issues") if isinstance(report, Mapping) else None
    out: dict[str, str] = {}
    for issue in issues if isinstance(issues, list) else ():
        if isinstance(issue, Mapping):
            text = _sentence(str(issue.get("recommendation") or ""))
            if text is not None:
                out[str(issue.get("issue_key"))] = text
    return out


def _issue_name(key: str, recommendations: Mapping[str, str]) -> str | None:
    if key in recommendations:
        return recommendations[key]
    name = CHECK_NAMES.get(key.split(":", 1)[0].upper())
    return None if name is None else f"{name}."


def _on_path(reason: str) -> str | None:
    """A reason that starts with a field path."""
    path, sep, rest = reason.partition(": ")
    name = field_name(path) if sep else None
    if name is None:
        return None
    if rest == _KEPT:
        return f"{name}: the fix had to keep this as it was, but it changed."
    if rest == _CRITICAL:
        return f"{name}: the fix changed an important product fact."
    claim = _CLAIM.fullmatch(rest)
    if claim is not None:
        fact = claim["fact"].replace("_", " ")
        return f"{name}: the new text says something about {fact} that your product facts do not."
    return _message(rest, path, name) or f"{name}: this did not pass the check."


def _worded(check: str, reason: str, recommendations: Mapping[str, str]) -> str | None:
    """One stored reason in the seller's words, or None for a shape not known here."""
    if reason in _FIXED:
        return _FIXED[reason]
    if reason == f"The {check} check failed.":  # a check that gave no reason
        return None
    if check in ("rescore", "regression"):
        unmeasured = _UNMEASURED.fullmatch(reason)
        if unmeasured is not None:
            ids = unmeasured["ids"].split(", ")
            names = [CHECK_NAMES[i] for i in ids if i in CHECK_NAMES]
            head = "Kuinn could not check this again, so it cannot confirm the fix: "
            return f"{head}{'; '.join(names)}." if names else None
        for pattern, head in _ISSUE:
            found = pattern.fullmatch(reason)
            if found is not None:
                name = _issue_name(found["key"], recommendations)
                return None if name is None else head + name
        lower = _LOWER.fullmatch(reason)
        if lower is not None:
            return f"The health score goes down from {lower['old']} to {lower['new']}."
        again = _NOT_AGAIN.fullmatch(reason)
        if again is not None:
            names = [CHECK_NAMES[i] for i in again["ids"].split(", ") if i in CHECK_NAMES]
            head = "Kuinn could not check this on the earlier text: "
            return f"{head}{'; '.join(names)}." if names else None
        had = _HAD_GATE.fullmatch(reason)
        if had is not None and had["id"] in CHECK_NAMES:
            return f"The earlier text does not pass this must-pass check: {CHECK_NAMES[had['id']]}."
        drop, gate = _DROP.fullmatch(reason), _GATE.fullmatch(reason)
        if drop is not None and drop["id"] in CHECK_NAMES:
            return f"{CHECK_NAMES[drop['id']]}: the score went down by {drop['n']} points."
        if gate is not None and gate["id"] in CHECK_NAMES:
            return f"A must-pass check now fails: {CHECK_NAMES[gate['id']]}."
        return _on_path(reason) if reason.endswith(f": {_KEPT}") else None
    if check == "deterministic":
        return _on_path(reason)
    if check == "marketplace":
        if reason.startswith(_PRE_EXISTING):
            found_before = _on_path(reason[len(_PRE_EXISTING) :])
            return f"Already there before this fix. {found_before}" if found_before else None
        return _on_path(reason) or _message(reason)
    return None


def _general(check: str, outcome: str) -> str:
    if outcome == "passed":
        return _GENERAL_PASSED
    if check == "marketplace" and outcome == "not_validated":
        return _NOT_TESTED
    return _GENERAL.get(check, _GENERAL_OTHER)


def seller_reasons(checks: Sequence[Any], report: object = None) -> list[Any]:
    """The checks of one stored `FixValidation` with their reasons in the seller's words, once
    each (module docstring). `report`: the round's stored re-score report. The stored value is
    never changed: every check is a copy."""
    recommendations = _recommendations(report)
    out: list[Any] = []
    for item in checks:
        one = item if isinstance(item, Mapping) else {}
        check, outcome = str(one.get("check")), str(one.get("outcome"))
        stored = one.get("reasons")
        reasons = [
            _safely_worded(check, str(r), recommendations) or _general(check, outcome)
            for r in (stored if isinstance(stored, list | tuple) else ())
        ]
        out.append({**one, "reasons": list(dict.fromkeys(reasons))})
    return out


def _safely_worded(check: str, reason: str, recommendations: Mapping[str, str]) -> str | None:
    """`_worded`, or None when a reason of an unexpected shape makes it raise: the caller then
    says the general sentence."""
    try:
        return _worded(check, reason, recommendations)
    except Exception:  # total by contract (module docstring)
        return None
