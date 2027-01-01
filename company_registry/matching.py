"""Moteur explicable de rapprochement, confiance, provenance et doublons.

Principes stricts :
- L'identifiant officiel exact dans la meme juridiction prime toujours.
- Ne JAMAIS fusionner deux entreprises uniquement parce que leurs noms se ressemblent.
- Un score technique n'est JAMAIS presente comme une certification juridique.
- Les cas ambigus sont explicitement marques pour confirmation humaine.
- Les divergences entre sources sont tracees et exposees (jamais masquees).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from difflib import SequenceMatcher
from typing import Any

from .models import CompanyIdentifier, NormalizedCompany
from .normalize import (
    canonicalize_identifier,
    normalize_address_text,
    normalize_country_code,
    normalize_legal_name,
    normalize_postal_code,
)

TIER_RANK = {
    "official_registry": 5,
    "official_aggregator": 4,
    "tax_validation": 3,
    "open_aggregator": 2,
    "commercial_aggregator": 1,
}


@dataclass
class MatchDecision:
    level: str  # exact | strong | probable | ambiguous | no_match
    score: float  # 0.0 -> 100.0 (technique et explicable, jamais juridique)
    same_entity: bool
    auto_merge_allowed: bool
    requires_human_review: bool
    score_breakdown: dict[str, float] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    not_legal_certification: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DuplicateAssessment:
    status: str  # known_company | potential_alias | multi_registry_match | potential_duplicate | distinct_homonym | new_company
    matched_company_id: str | int | None = None
    match_level: str = "no_match"
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)
    requires_human_review: bool = False
    block_auto_create: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _name_similarity(a: str | None, b: str | None) -> float:
    na = normalize_legal_name(a, strip_suffix=True)
    nb = normalize_legal_name(b, strip_suffix=True)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    seq = SequenceMatcher(None, na, nb).ratio()
    ta = set(na.split())
    tb = set(nb.split())
    jaccard = len(ta & tb) / len(ta | tb) if (ta and tb) else 0.0
    return round(max(seq, (seq * 0.6 + jaccard * 0.4)), 4)


def _id_set(company: NormalizedCompany) -> set[tuple[str, str, str]]:
    """Retourne {(country, id_type, normalized_value)} comparable."""
    items: set[tuple[str, str, str]] = set()
    cc = normalize_country_code(company.country_code) or ""
    for ident in company.identifiers:
        icc = normalize_country_code(ident.country_code) or cc
        norm = canonicalize_identifier(ident.normalized_value or ident.value, ident.id_type)
        if norm:
            items.add((icc, ident.id_type.upper(), norm))
            # Un SIRET (14) porte le SIREN (9) dans ses 9 premiers chiffres.
            if ident.id_type.upper() == "SIRET" and len(norm) == 14 and norm.isdigit():
                items.add((icc, "SIREN", norm[:9]))
    if company.registration_number:
        norm = canonicalize_identifier(company.registration_number)
        if norm:
            items.add((cc, "REGISTER_ID", norm))
    if company.legal_identifier:
        norm = canonicalize_identifier(company.legal_identifier)
        if norm:
            items.add((cc, "LEI" if len(norm) == 20 else "LEGAL_ID", norm))
    return items


def _shared_identifiers(a: NormalizedCompany, b: NormalizedCompany) -> list[tuple[str, str, str]]:
    sa = _id_set(a)
    sb = _id_set(b)
    exact = sa & sb
    # Permet aussi le croisement (cc, *, value) si REGISTER_ID vs SIREN/ORGNR/CRN
    if not exact:
        vals_a = {(cc, v): t for (cc, t, v) in sa if len(v) >= 7}
        vals_b = {(cc, v): t for (cc, t, v) in sb if len(v) >= 7}
        for (cc, v) in set(vals_a) & set(vals_b):
            if cc or vals_a[(cc, v)] == "LEI" or vals_b[(cc, v)] == "LEI":
                exact.add((cc, vals_a[(cc, v)], v))
    return sorted(exact)


def _address_score(a: NormalizedCompany, b: NormalizedCompany) -> tuple[float, list[str], list[dict[str, Any]]]:
    reasons: list[str] = []
    conflicts: list[dict[str, Any]] = []
    addr_a = a.address
    addr_b = b.address
    if not addr_a or not addr_b:
        return 0.0, reasons, conflicts

    score = 0.0
    pc_a = normalize_postal_code(addr_a.postal_code)
    pc_b = normalize_postal_code(addr_b.postal_code)
    city_a = normalize_address_text(addr_a.city)
    city_b = normalize_address_text(addr_b.city)
    st_a = normalize_address_text(addr_a.street or addr_a.formatted)
    st_b = normalize_address_text(addr_b.street or addr_b.formatted)

    if pc_a and pc_b:
        if pc_a == pc_b:
            score += 8.0
            reasons.append("matching_postal_code")
        else:
            conflicts.append({
                "field": "postal_code",
                "values": [addr_a.postal_code, addr_b.postal_code],
                "providers": [a.provider_id, b.provider_id],
            })
    if city_a and city_b:
        city_sim = SequenceMatcher(None, city_a, city_b).ratio()
        if city_sim >= 0.9:
            score += 6.0
            reasons.append("matching_city")
        elif city_sim < 0.5:
            conflicts.append({
                "field": "city",
                "values": [addr_a.city, addr_b.city],
                "providers": [a.provider_id, b.provider_id],
            })
    if st_a and st_b:
        st_sim = SequenceMatcher(None, st_a, st_b).ratio()
        if st_sim >= 0.85:
            score += 6.0
            reasons.append("matching_street")
    return score, reasons, conflicts


def match_company_pair(a: NormalizedCompany, b: NormalizedCompany) -> MatchDecision:
    """Compare deux enregistrements normalises et produit une decision explicable."""
    breakdown: dict[str, float] = {}
    reasons: list[str] = []
    conflicts: list[dict[str, Any]] = []

    cc_a = normalize_country_code(a.country_code)
    cc_b = normalize_country_code(b.country_code)
    if cc_a and cc_b:
        if cc_a == cc_b:
            breakdown["country"] = 10.0
            reasons.append("same_country")
        else:
            conflicts.append({
                "field": "country_code",
                "values": [cc_a, cc_b],
                "providers": [a.provider_id, b.provider_id],
            })
            return MatchDecision(
                level="no_match",
                score=0.0,
                same_entity=False,
                auto_merge_allowed=False,
                requires_human_review=False,
                score_breakdown={"country": 0.0},
                reasons=["different_country"],
                conflicts=conflicts,
            )

    shared_ids = _shared_identifiers(a, b)
    has_official_id_match = False
    if shared_ids:
        has_official_id_match = True
        breakdown["official_identifier"] = 60.0
        reasons.append(f"exact_identifier_match:{','.join(f'{t}={v}' for _, t, v in shared_ids)}")
    else:
        # Detecte des identifiants du meme type dans le meme pays mais differents -> anti-fusion homonymes!
        ids_a = {(cc, t): v for (cc, t, v) in _id_set(a) if t in {"SIREN", "ORGNR", "YTUNNUS", "CRN", "LEI", "CIK"}}
        ids_b = {(cc, t): v for (cc, t, v) in _id_set(b) if t in {"SIREN", "ORGNR", "YTUNNUS", "CRN", "LEI", "CIK"}}
        for k in set(ids_a) & set(ids_b):
            if ids_a[k] != ids_b[k]:
                conflicts.append({
                    "field": f"identifier:{k[1]}",
                    "values": [ids_a[k], ids_b[k]],
                    "providers": [a.provider_id, b.provider_id],
                })
                return MatchDecision(
                    level="no_match",
                    score=10.0,
                    same_entity=False,
                    auto_merge_allowed=False,
                    requires_human_review=False,
                    score_breakdown={"official_identifier": 0.0},
                    reasons=["conflicting_official_identifier_homonym"],
                    conflicts=conflicts,
                )

    # Noms legaux, commerciaux et anciennes denominations
    names_a = [x for x in [a.legal_name, a.trade_name, *a.former_names] if x]
    names_b = [x for x in [b.legal_name, b.trade_name, *b.former_names] if x]
    legal_sim = _name_similarity(a.legal_name, b.legal_name)
    best_name_sim = legal_sim
    used_former_name = False
    for na in names_a:
        for nb in names_b:
            sim = _name_similarity(na, nb)
            if sim > best_name_sim:
                best_name_sim = sim
                if na != a.legal_name or nb != b.legal_name:
                    used_former_name = True

    if best_name_sim >= 0.96:
        breakdown["name"] = 20.0
        reasons.append("former_or_trade_name_exact" if used_former_name else "legal_name_exact")
    elif best_name_sim >= 0.85:
        breakdown["name"] = round(20.0 * best_name_sim, 2)
        reasons.append("name_high_similarity")
    elif best_name_sim >= 0.65:
        breakdown["name"] = round(15.0 * best_name_sim, 2)
        reasons.append("name_partial_similarity")
    else:
        breakdown["name"] = 0.0
        if has_official_id_match:
            conflicts.append({
                "field": "legal_name",
                "values": [a.legal_name, b.legal_name],
                "providers": [a.provider_id, b.provider_id],
            })
            reasons.append("identifier_match_with_name_divergence")

    addr_pts, addr_reasons, addr_conflicts = _address_score(a, b)
    if addr_pts > 0:
        breakdown["address"] = addr_pts
        reasons.extend(addr_reasons)
    conflicts.extend(addr_conflicts)

    # Statut d'activite (signalement de divergence entre sources)
    if a.activity_status and b.activity_status and a.activity_status != "unknown" and b.activity_status != "unknown":
        if a.activity_status == b.activity_status:
            breakdown["status"] = 5.0
            reasons.append("matching_activity_status")
        else:
            conflicts.append({
                "field": "activity_status",
                "values": [a.activity_status, b.activity_status],
                "providers": [a.provider_id, b.provider_id],
            })

    total = round(min(100.0, sum(breakdown.values())), 2)

    # Regles de decision strictes : jamais de fusion automatique sur nom seul !
    if has_official_id_match and best_name_sim >= 0.65:
        return MatchDecision(
            level="exact",
            score=max(total, 90.0),
            same_entity=True,
            auto_merge_allowed=True,
            requires_human_review=bool(conflicts),
            score_breakdown=breakdown,
            reasons=reasons,
            conflicts=conflicts,
        )
    if has_official_id_match:
        return MatchDecision(
            level="strong",
            score=max(total, 75.0),
            same_entity=True,
            auto_merge_allowed=False,
            requires_human_review=True,
            score_breakdown=breakdown,
            reasons=reasons,
            conflicts=conflicts,
        )
    if best_name_sim >= 0.90 and addr_pts >= 14.0 and not any(c["field"] in {"postal_code", "city"} for c in addr_conflicts):
        return MatchDecision(
            level="strong",
            score=min(total, 84.0),
            same_entity=False,
            auto_merge_allowed=False,  # pas d'ID officiel commun -> verification humaine
            requires_human_review=True,
            score_breakdown=breakdown,
            reasons=reasons + ["no_shared_official_identifier"],
            conflicts=conflicts,
        )
    if best_name_sim >= 0.80 and addr_pts >= 8.0:
        return MatchDecision(
            level="probable",
            score=total,
            same_entity=False,
            auto_merge_allowed=False,
            requires_human_review=True,
            score_breakdown=breakdown,
            reasons=reasons,
            conflicts=conflicts,
        )
    if best_name_sim >= 0.78:
        return MatchDecision(
            level="ambiguous",
            score=total,
            same_entity=False,
            auto_merge_allowed=False,
            requires_human_review=True,
            score_breakdown=breakdown,
            reasons=reasons + ["name_only_similarity_insufficient_for_merge"],
            conflicts=conflicts,
        )
    return MatchDecision(
        level="no_match",
        score=total,
        same_entity=False,
        auto_merge_allowed=False,
        requires_human_review=False,
        score_breakdown=breakdown,
        reasons=reasons,
        conflicts=conflicts,
    )


def compute_freshness_status(fetched_at_iso: str | None, *, now: datetime | None = None) -> str:
    if not fetched_at_iso:
        return "unknown"
    try:
        dt = datetime.fromisoformat(fetched_at_iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
    except ValueError:
        return "unknown"
    ref = now or datetime.now(UTC)
    age_days = (ref - dt).total_seconds() / 86400.0
    if age_days <= 30:
        return "fresh"
    if age_days <= 180:
        return "aging"
    return "stale"


def _merge_cluster(records: list[NormalizedCompany]) -> dict[str, Any]:
    """Fusionne des enregistrements prouves compatibles sans effacer leur provenance."""
    ordered = sorted(records, key=lambda r: -TIER_RANK.get(r.source_tier, 0))
    primary = ordered[0]

    identifiers_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    provenance_list: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    former_names: list[str] = []
    officers: list[dict[str, Any]] = []
    representatives: list[dict[str, Any]] = []
    ownership: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    warnings: list[str] = []

    seen_names: set[str] = set()
    official_confirmed = False
    for rec in ordered:
        is_official = rec.source_tier in ("official_registry", "official_aggregator", "tax_validation")
        if is_official:
            official_confirmed = True
        sources.append({
            "provider_id": rec.provider_id,
            "source_tier": rec.source_tier,
            "official_confirmation": is_official,
            "fetched_at": rec.fetched_at,
            "freshness_status": compute_freshness_status(rec.source_updated_at or rec.fetched_at),
            "source_url": rec.source_url,
            "source_updated_at": rec.source_updated_at,
        })
        for ident in rec.identifiers:
            key = (normalize_country_code(ident.country_code) or "", ident.id_type.upper(), ident.normalized_value)
            existing = identifiers_map.get(key)
            entry = ident.to_dict()
            entry["source_provider"] = rec.provider_id
            if existing is None or (entry.get("verified_official") and not existing.get("verified_official")):
                identifiers_map[key] = entry
        for fn in [rec.legal_name, *rec.former_names]:
            key = normalize_legal_name(fn, strip_suffix=False)
            if fn and key not in seen_names:
                seen_names.add(key)
                if fn != primary.legal_name:
                    former_names.append(fn)
        officers.extend(o.to_dict() for o in rec.officers)
        representatives.extend(r.to_dict() for r in rec.representatives)
        ownership.extend(rec.ownership_relations)
        warnings.extend(rec.warnings)
        provenance_list.extend(p.to_dict() for p in rec.provenance)

        # Signale les divergences explicites vs la source prioritaire
        if rec is not primary:
            decision = match_company_pair(primary, rec)
            for c in decision.conflicts:
                if c not in conflicts:
                    conflicts.append(c)

    # Champs principaux : priorite a la source officielle la plus elevee, sans inventer
    trade_name = next((r.trade_name for r in ordered if r.trade_name), None)
    address = next((r.address for r in ordered if r.address and (r.address.city or r.address.street or r.address.formatted)), None)
    legal_form = next((r.legal_form for r in ordered if r.legal_form), None)
    activity_status = next((r.activity_status for r in ordered if r.activity_status and r.activity_status != "unknown"), "unknown")
    creation_date = next((r.creation_date for r in ordered if r.creation_date), None)
    closure_date = next((r.closure_date for r in ordered if r.closure_date), None)
    reg_num = next((r.registration_number for r in ordered if r.registration_number), None)
    legal_id = next((r.legal_identifier for r in ordered if r.legal_identifier), None)

    return {
        "legal_name": primary.legal_name,
        "trade_name": trade_name,
        "former_names": former_names,
        "country_code": primary.country_code,
        "jurisdiction": primary.jurisdiction,
        "registration_number": reg_num,
        "legal_identifier": legal_id,
        "identifiers": list(identifiers_map.values()),
        "address": address.to_dict() if address else None,
        "legal_form": legal_form,
        "activity_status": activity_status,
        "creation_date": creation_date,
        "closure_date": closure_date,
        "officers": officers,
        "representatives": representatives,
        "ownership_relations": ownership,
        "official_confirmation": official_confirmed,
        "confidence_level": (
            "official_confirmed" if official_confirmed and not conflicts
            else "official_with_conflicts" if official_confirmed
            else "aggregator_only_unconfirmed"
        ),
        "sources": sources,
        "provenance": provenance_list,
        "conflicts": conflicts,
        "warnings": sorted(set(warnings)),
        "not_legal_certification": True,
    }


def cluster_and_merge(records: Iterable[NormalizedCompany]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Regroupe uniquement les enregistrements avec auto_merge_allowed=True."""
    clusters: list[list[NormalizedCompany]] = []
    all_conflicts: list[dict[str, Any]] = []

    for rec in records:
        placed = False
        for cluster in clusters:
            decision = match_company_pair(cluster[0], rec)
            if decision.auto_merge_allowed:
                cluster.append(rec)
                all_conflicts.extend(decision.conflicts)
                placed = True
                break
            elif decision.level in ("strong", "probable", "ambiguous"):
                all_conflicts.append({
                    "type": "unmerged_potential_match",
                    "level": decision.level,
                    "score": decision.score,
                    "providers": [cluster[0].provider_id, rec.provider_id],
                    "names": [cluster[0].legal_name, rec.legal_name],
                    "reasons": decision.reasons,
                })
        if not placed:
            clusters.append([rec])

    merged = [_merge_cluster(c) for c in clusters]
    return merged, all_conflicts


def resolve_duplicates(
    candidate: NormalizedCompany | dict[str, Any],
    existing_companies: Iterable[dict[str, Any]],
) -> DuplicateAssessment:
    """Compare une entreprise candidate avec les entreprises deja presentes dans BatiSwift."""
    if isinstance(candidate, dict):
        cand_obj = NormalizedCompany(
            provider_id="candidate",
            source_tier="open_aggregator",
            fetched_at="",
            legal_name=candidate.get("legal_name") or "",
            country_code=candidate.get("country_code"),
            jurisdiction=candidate.get("jurisdiction"),
            trade_name=candidate.get("trade_name"),
            former_names=list(candidate.get("former_names") or []),
            registration_number=candidate.get("registration_number"),
            legal_identifier=candidate.get("legal_identifier"),
            identifiers=[
                CompanyIdentifier(
                    id_type=i.get("id_type", "REGISTER_ID"),
                    value=i.get("value", ""),
                    normalized_value=i.get("normalized_value") or i.get("value", ""),
                    country_code=i.get("country_code") or candidate.get("country_code"),
                    verified_official=bool(i.get("verified_official")),
                )
                for i in (candidate.get("identifiers") or [])
                if i.get("value")
            ],
            activity_status=candidate.get("activity_status"),
        )
    else:
        cand_obj = candidate

    best: DuplicateAssessment | None = None
    for existing in existing_companies:
        ex_obj = NormalizedCompany(
            provider_id="batiswift_db",
            source_tier="official_registry",
            fetched_at="",
            legal_name=existing.get("legal_name") or "",
            country_code=existing.get("country_code"),
            jurisdiction=existing.get("jurisdiction"),
            trade_name=existing.get("trade_name"),
            former_names=list(existing.get("former_names") or []),
            registration_number=existing.get("registration_number"),
            legal_identifier=existing.get("legal_identifier"),
            identifiers=[
                CompanyIdentifier(
                    id_type=i.get("id_type", "REGISTER_ID"),
                    value=i.get("value", ""),
                    normalized_value=i.get("normalized_value") or i.get("value", ""),
                    country_code=i.get("country_code") or existing.get("country_code"),
                    verified_official=bool(i.get("verified_official")),
                )
                for i in (existing.get("identifiers") or [])
                if i.get("value")
            ],
            activity_status=existing.get("activity_status"),
        )
        decision = match_company_pair(cand_obj, ex_obj)
        ex_id = existing.get("id")

        if decision.level == "exact":
            former_hit = any("former_or_trade_name" in r for r in decision.reasons)
            cand = DuplicateAssessment(
                status="potential_alias" if former_hit else "known_company",
                matched_company_id=ex_id,
                match_level="exact",
                score=decision.score,
                reasons=decision.reasons,
                requires_human_review=bool(decision.conflicts),
                block_auto_create=True,
            )
        elif decision.level == "strong":
            cand = DuplicateAssessment(
                status="multi_registry_match" if "exact_identifier_match" in " ".join(decision.reasons) else "potential_duplicate",
                matched_company_id=ex_id,
                match_level="strong",
                score=decision.score,
                reasons=decision.reasons,
                requires_human_review=True,
                block_auto_create=True,
            )
        elif decision.level in ("probable", "ambiguous"):
            cand = DuplicateAssessment(
                status="potential_duplicate",
                matched_company_id=ex_id,
                match_level=decision.level,
                score=decision.score,
                reasons=decision.reasons,
                requires_human_review=True,
                block_auto_create=False,
            )
        elif "conflicting_official_identifier_homonym" in decision.reasons:
            cand = DuplicateAssessment(
                status="distinct_homonym",
                matched_company_id=ex_id,
                match_level="no_match",
                score=decision.score,
                reasons=decision.reasons,
                requires_human_review=False,
                block_auto_create=False,
            )
        else:
            continue

        if best is None or cand.score > best.score:
            best = cand

    return best or DuplicateAssessment(status="new_company")
