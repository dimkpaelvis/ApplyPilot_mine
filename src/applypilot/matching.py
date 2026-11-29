"""Applicant eligibility and candidate suitability decision engine.

This module deliberately separates:
- discovery eligibility (remote + employment type + searchable market),
- applicant eligibility (whether the candidate may work from the role's
  explicitly stated location),
- candidate suitability (seniority/experience fit),
- flexible preferences (ranking and auto-apply routing).

Unknown evidence is never treated as a pass. This is not legal advice and does
not determine immigration or right-to-work status.
"""
from __future__ import annotations

import re
from typing import Any

from applypilot.config import load_search_config

_COUNTRY_ALIASES = {
    "united kingdom": ("united kingdom", "uk", "great britain", "england", "scotland", "wales", "northern ireland"),
    "ireland": ("ireland", "republic of ireland"),
    "united states": ("united states", "united states of america", "usa", "u.s.a.", "us", "u.s."),
    "canada": ("canada",),
    "australia": ("australia",),
    "new zealand": ("new zealand",),
    "south africa": ("south africa",),
    "singapore": ("singapore",),
}


def _text(value: Any) -> str:
    return str(value or "").strip().casefold()


def _country_terms(country: str) -> tuple[str, ...]:
    key = _text(country)
    for aliases in _COUNTRY_ALIASES.values():
        if key in aliases:
            return aliases
    return (key,) if key else ()


def _contains_country(text: str, country: str) -> bool:
    return any(
        re.search(r"(?<![a-z])" + re.escape(term) + r"(?![a-z])", text)
        for term in _country_terms(country)
    )


def _profile_country(profile: dict, cfg: dict) -> str:
    matching = cfg.get("matching", {})
    return str(
        matching.get("candidate_country")
        or profile.get("personal", {}).get("country")
        or ""
    ).strip()


_COUNTRY_PATTERN = "|".join(
    re.escape(term)
    for term in sorted(
        {term for aliases in _COUNTRY_ALIASES.values() for term in aliases},
        key=len,
        reverse=True,
    )
)
_COUNTRY_LIST = (
    rf"(?:the )?(?:{_COUNTRY_PATTERN})(?![a-z])"
    rf"(?:(?:,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+|\s*/\s*)"
    rf"(?:the )?(?:{_COUNTRY_PATTERN})(?![a-z]))*"
)
_COUNTRY_RESTRICTIONS = (
    rf"\b(?:must|need to|required to) (?:be )?(?:based|located|reside|live|sit) in (?P<countries>{_COUNTRY_LIST})",
    rf"\b(?:remote|work) (?:only )?(?:within|from) (?P<countries>{_COUNTRY_LIST})",
    rf"\b(?P<countries>{_COUNTRY_LIST}) (?:residents|based applicants) only\b",
    rf"(?:^|[\n:(]|\bremote\s*[-–]?)\s*(?P<countries>{_COUNTRY_LIST}) only\b",
    rf"\b(?:requires? |must have )?(?:right to work|work authori[sz]ation) in (?P<countries>{_COUNTRY_LIST})",
)
_COUNTRY_ACCEPTANCE = (
    (
        rf"\b(?:open to|accepting|available to) (?:applicants|candidates) (?:in|from) "
        rf"(?P<countries>{_COUNTRY_LIST})"
    ),
    rf"\b(?:applicants|candidates) (?:can|may) be based in (?P<countries>{_COUNTRY_LIST})",
)


def _years_required(text: str) -> float | None:
    patterns = (
        r"(?:at least|minimum of|min\.?|no less than)\s*(\d+(?:\.\d+)?)\s*\+?\s*years?",
        r"\b(\d+(?:\.\d+)?)\s*\+\s*years?(?: of experience| experience| exp)?",
        r"\b(\d+(?:\.\d+)?)\s+years? of (?:relevant |professional )?experience",
    )
    values = []
    for pattern in patterns:
        values.extend(float(match) for match in re.findall(pattern, text))
    return max(values) if values else None


def _years_available(profile: dict) -> float | None:
    raw = profile.get("experience", {}).get("years_of_experience_total")
    match = re.search(r"\d+(?:\.\d+)?", str(raw or ""))
    return float(match.group()) if match else None


def _profile_skills(profile: dict) -> set[str]:
    boundary = profile.get("skills_boundary", {})
    values: list[str] = []
    for key in ("programming_languages", "languages", "frameworks", "tools", "platforms", "databases"):
        raw = boundary.get(key) or []
        values.extend([str(item) for item in raw] if isinstance(raw, list) else [str(raw)])
    return {item.strip().casefold() for item in values if item.strip()}


def _evaluate_applicant(job: dict, profile: dict, cfg: dict) -> tuple[str, list[str]]:
    matching = cfg.get("matching", {})
    candidate_country = _profile_country(profile, cfg)
    location = _text(job.get("location"))
    description = _text(job.get("full_description") or job.get("description"))
    combined = f"{location}\n{description}"
    reasons: list[str] = []

    if not candidate_country:
        return "unverified", ["candidate_country_not_configured"]

    restrictions = [
        match["countries"]
        for pattern in _COUNTRY_RESTRICTIONS
        for match in re.finditer(pattern, combined)
    ]
    for countries in restrictions:
        if not _contains_country(countries, candidate_country):
            return "rejected", ["explicit_applicant_country_restriction"]

    accepted = restrictions + [
        match["countries"]
        for pattern in _COUNTRY_ACCEPTANCE
        for match in re.finditer(pattern, description)
    ]
    if any(_contains_country(countries, candidate_country) for countries in accepted):
        status = "eligible"
        reasons.append("explicit_candidate_country_acceptance")
    elif _contains_country(location, candidate_country):
        status = "eligible"
        reasons.append("candidate_country_present_in_job_location")
    else:
        status = "unverified"
        reasons.append("candidate_country_acceptance_not_established")

    timezone_terms = ("must sit in est", "must sit in cst", "must be in est", "must be in cst",
                      "est or cst time zones", "eastern or central time zone")
    if any(term in combined for term in timezone_terms):
        reasons.append("timezone_constraint_requires_candidate_confirmation")
        if matching.get("timezone_policy", "review") == "reject":
            return "rejected", reasons
        if status == "eligible":
            status = "unverified"

    # Remote and part-time listings can still require fixed daytime coverage.
    if re.search(
        r"\b(?:must|need to|required to) (?:be available|work|be online|provide coverage)"
        r"[^.!?\n]{0,35}\b(?:core|business|office|working) hours\b"
        r"|\b(?:working hours|shift|schedule)\s*[:–-]?\s*"
        r"(?:0?[89]|1[01])(?::[0-5]\d)?\s*(?:a\.?m\.?)?\s*(?:to|[-–—])\s*"
        r"(?:1[3-9]|20|[1-8](?::[0-5]\d)?\s*p\.?m\.?)\b",
        description,
    ):
        reasons.append("fixed_daytime_schedule_requires_candidate_confirmation")
        if status == "eligible":
            status = "unverified"

    # Work-authorisation claims are only assessed when the profile explicitly
    # records an answer for that same country. Never infer from citizenship.
    auth_required = re.search(
        r"\b(?:work authorization|work authorisation|right to work|"
        r"authorized to work|authorised to work)\b",
        combined,
    )
    if auth_required:
        auth = profile.get("work_authorization", {})
        auth_country = _text(auth.get("country"))
        if auth_country and _contains_country(candidate_country.casefold(), auth_country):
            if auth.get("legally_authorized") is False:
                return "rejected", reasons + ["work_authorisation_requirement_not_met"]
            if auth.get("legally_authorized") is not True:
                status = "unverified"
                reasons.append("work_authorisation_unverified")
        else:
            status = "unverified"
            reasons.append("country_specific_work_authorisation_unverified")

    return status, reasons


def evaluate_job_match(job: dict, profile: dict, fit_score: int | None = None,
                       config: dict | None = None) -> dict:
    """Evaluate applicant eligibility, suitability, flexible preferences and route."""
    cfg = config if config is not None else (load_search_config() or {})
    matching = cfg.get("matching", {})
    strict = matching.get("strict", {})
    flexible = matching.get("flexible", {})
    description = _text(job.get("full_description") or job.get("description"))
    title = _text(job.get("title"))
    combined = f"{title}\n{description}"

    applicant_status, applicant_reasons = _evaluate_applicant(job, profile, cfg)

    # Explicit required experience is a deterministic suitability gate only
    # when the candidate's experience is known. Missing profile evidence means
    # review, not an invented pass or rejection.
    required_years = _years_required(combined)
    candidate_years = _years_available(profile)
    suitability_reasons: list[str] = []
    if required_years is not None and candidate_years is None:
        suitability = "review"
        suitability_reasons.append("candidate_years_of_experience_not_configured")
    elif required_years is not None and candidate_years is not None and candidate_years < required_years:
        suitability = "unsuitable"
        suitability_reasons.append(
            f"requires_{required_years:g}_years_candidate_has_{candidate_years:g}"
        )
    else:
        suitability = "suitable"
        if required_years is not None:
            suitability_reasons.append("required_experience_threshold_met")
        elif re.search(r"\b(senior|lead|principal|staff|director|manager)\b", title):
            suitability = "review"
            suitability_reasons.append("senior_level_title_requires_review")
        else:
            suitability_reasons.append("no_explicit_minimum_experience_detected")

    # Flexible match: role-family and skill preferences are independently
    # scored. Only configured categories are considered; empty preferences
    # cannot silently make a job an auto-apply match.
    role_terms = [str(x).casefold() for x in flexible.get("role_keywords", [])]
    preferred_skills = [str(x).casefold() for x in flexible.get("preferred_skills", [])]
    role_configured = bool(role_terms)
    skills_configured = bool(preferred_skills)
    role_met = any(term in title for term in role_terms) if role_configured else None
    skills = _profile_skills(profile)
    job_skill_hits = [skill for skill in preferred_skills if skill in skills and skill in combined]
    skills_met = bool(job_skill_hits) if skills_configured else None

    score_parts = []
    if role_configured:
        score_parts.append(50 if role_met else 0)
    if skills_configured:
        score_parts.append(round(50 * len(job_skill_hits) / len(preferred_skills)))
    if fit_score is not None:
        min_fit = int(flexible.get("minimum_fit_score", 8))
        score_parts.append(100 if fit_score >= min_fit else round(100 * fit_score / max(min_fit, 1)))
    flexible_score = round(sum(score_parts) / len(score_parts)) if score_parts else 0

    configured_flexible_checks = [value for value in (role_met, skills_met) if value is not None]
    all_flexible_met = bool(configured_flexible_checks) and all(configured_flexible_checks)
    if fit_score is not None:
        all_flexible_met = all_flexible_met and fit_score >= int(flexible.get("minimum_fit_score", 8))
    elif flexible.get("minimum_fit_score") is not None:
        all_flexible_met = False

    if applicant_status == "rejected" or suitability == "unsuitable":
        route = "rejected"
    elif applicant_status != "eligible" or suitability == "review":
        route = "review_required"
    elif all_flexible_met:
        route = "auto_apply_queue" if matching.get("auto_apply", {}).get("enabled", False) else "manual_review"
    else:
        route = "manual_review"

    auto_apply_qualified = (
        route == "auto_apply_queue"
        and bool(matching.get("auto_apply", {}).get("enabled", False))
        and strict.get("require_explicit_applicant_country", True)
    )

    return {
        "applicant_eligibility": applicant_status,
        "applicant_eligibility_reason": ",".join(applicant_reasons) or None,
        "candidate_suitability": suitability,
        "suitability_score": 100 if suitability == "suitable" else 0 if suitability == "unsuitable" else 50,
        "flexible_score": flexible_score,
        "suitability_reason": ",".join(suitability_reasons) or None,
        "flexible_criteria_met": int(all_flexible_met),
        "decision_route": route,
        "auto_apply_qualified": int(auto_apply_qualified),
    }
