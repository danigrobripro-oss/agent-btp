"""Evaluation prudente de l'autorite d'un demandeur sur une entreprise.

L'existence legale d'une entreprise ne prouve JAMAIS que le demandeur a le
droit d'administrer son espace BatiSwift. Ce module distingue :
- historical_founder
- current_director
- current_legal_representative
- applicant
- workspace_admin
- company_member

Aucune attribution automatique de controle sur simple correspondance de nom !
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

from .models import CompanyOfficer
from .normalize import fold_text

AUTHORITY_ROLES = (
    "historical_founder",
    "current_director",
    "current_legal_representative",
    "applicant",
    "workspace_admin",
    "company_member",
)

_LEGAL_REP_KEYWORDS = (
    "president", "gerant", "directeur general", "dg", "ceo",
    "managing director", "administrateur delegue", "legal representative",
    "representant legal", "associe gerant",
)


@dataclass
class AuthorityCheckResult:
    authority_role_candidate: str
    verification_status: str  # manual_review_required | pending_documentary_proof | unverified_applicant | rejected_mismatch
    auto_grant_admin: bool
    manual_review_required: bool
    reasons: list[str] = field(default_factory=list)
    matched_officers: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    legal_control_distinct_from_workspace: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _name_tokens(name: str | None) -> set[str]:
    return {t for t in fold_text(name).split() if len(t) >= 2}


def evaluate_authority(
    applicant_name: str | None,
    officers: Iterable[CompanyOfficer | dict[str, Any]],
    *,
    requested_role: str = "applicant",
    has_verified_document: bool = False,
) -> AuthorityCheckResult:
    """Evalue le niveau d'autorite sans jamais octroyer l'admin sur le nom seul."""
    req_role = requested_role if requested_role in AUTHORITY_ROLES else "applicant"
    app_tokens = _name_tokens(applicant_name)

    if req_role in ("company_member", "applicant") and not has_verified_document:
        return AuthorityCheckResult(
            authority_role_candidate=req_role,
            verification_status="unverified_applicant",
            auto_grant_admin=False,
            manual_review_required=True,
            reasons=["membership_or_admin_claim_requires_approval"],
            warnings=["company_existence_does_not_prove_authority"],
        )

    matched: list[dict[str, Any]] = []
    found_resigned = False
    found_current_rep = False
    found_current_director = False
    has_masked_data = False

    for raw in officers or []:
        if isinstance(raw, CompanyOfficer):
            full_name = raw.full_name
            role = raw.role or ""
            is_current = raw.is_current
            resigned_at = raw.resigned_at
        else:
            full_name = str(raw.get("full_name") or "")
            role = str(raw.get("role") or "")
            is_current = raw.get("is_current")
            resigned_at = raw.get("resigned_at")

        if "*" in full_name or "masqu" in fold_text(full_name):
            has_masked_data = True
            continue

        off_tokens = _name_tokens(full_name)
        if not app_tokens or not off_tokens:
            continue
        if app_tokens.issubset(off_tokens) or (len(app_tokens & off_tokens) >= 2 and app_tokens == off_tokens):
            info = {"full_name": full_name, "role": role, "is_current": is_current, "resigned_at": resigned_at}
            matched.append(info)
            if resigned_at or is_current is False:
                found_resigned = True
            elif any(kw in fold_text(role) for kw in _LEGAL_REP_KEYWORDS):
                found_current_rep = True
            else:
                found_current_director = True

    warnings = [
        "company_existence_does_not_prove_authority",
        "homonyms_and_mandate_changes_cannot_be_ruled_out_by_name_alone",
    ]
    if has_masked_data:
        warnings.append("some_officer_records_masked_or_redacted")

    if matched:
        if found_current_rep:
            candidate = "current_legal_representative"
            reasons = ["applicant_name_resembles_current_legal_representative"]
        elif found_current_director:
            candidate = "current_director"
            reasons = ["applicant_name_resembles_current_director"]
        elif found_resigned:
            candidate = "historical_founder"
            reasons = ["matched_officer_appears_resigned_or_historical"]
        else:
            candidate = req_role
            reasons = ["officer_name_match_inconclusive"]

        return AuthorityCheckResult(
            authority_role_candidate=candidate,
            verification_status="pending_documentary_proof" if not has_verified_document else "manual_review_required",
            # Regle absolue : JAMAIS d'attribution automatique d'admin sur simple correspondance de nom
            auto_grant_admin=False,
            manual_review_required=True,
            reasons=reasons,
            matched_officers=matched,
            warnings=warnings,
        )

    return AuthorityCheckResult(
        authority_role_candidate=req_role,
        verification_status="manual_review_required",
        auto_grant_admin=False,
        manual_review_required=True,
        reasons=["no_officer_match_found"],
        matched_officers=[],
        warnings=warnings,
    )
