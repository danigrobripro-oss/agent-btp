"""Modeles internes normalises du moteur international d'entreprises."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any


def utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


SOURCE_TIERS = (
    "official_registry",
    "official_aggregator",
    "open_aggregator",
    "commercial_aggregator",
    "tax_validation",
)


@dataclass(frozen=True)
class ProviderSpec:
    """Declaration formelle d'un fournisseur de donnees dans le registre."""

    provider_id: str
    name: str
    category: str  # official_registry | official_aggregator | open_aggregator | commercial_aggregator | tax_validation
    countries: tuple[str, ...]  # codes ISO-3166-1 alpha-2 ou ("*",) pour mondial
    jurisdictions: tuple[str, ...]
    data_accessible: tuple[str, ...]
    identifier_types: tuple[str, ...]
    access_mode: str  # rest_json | sso_rest | bulk_sftp | soap
    base_url: str
    docs_url: str
    auth_mode: str  # none | api_key | basic_api_key | oauth2 | sso_token | user_agent | commercial_token
    auth_env_vars: tuple[str, ...]
    rate_limit_per_minute: int
    terms_url: str
    license_name: str
    is_open_source: bool
    commercial_reuse_allowed: bool
    commercial_reuse_notes: str
    cost_model: str  # free | freemium | paid_subscription | contract
    default_enabled: bool
    priority: int  # plus petit = prioritaire
    supports_name_search: bool = True
    supports_id_lookup: bool = True
    supports_raw_retention: bool = True
    license_gate_env_var: str | None = None
    notes: str = ""

    def to_public_dict(self) -> dict[str, Any]:
        """Representation publique sans aucun secret ni configuration sensible."""
        return {
            "provider_id": self.provider_id,
            "name": self.name,
            "category": self.category,
            "countries": list(self.countries),
            "data_accessible": list(self.data_accessible),
            "identifier_types": list(self.identifier_types),
            "access_mode": self.access_mode,
            "docs_url": self.docs_url,
            "auth_mode": self.auth_mode,
            "rate_limit_per_minute": self.rate_limit_per_minute,
            "license_name": self.license_name,
            "is_open_source": self.is_open_source,
            "commercial_reuse_allowed": self.commercial_reuse_allowed,
            "cost_model": self.cost_model,
            "supports_name_search": self.supports_name_search,
            "supports_id_lookup": self.supports_id_lookup,
            "priority": self.priority,
        }


@dataclass(frozen=True)
class CompanyIdentifier:
    id_type: str  # SIREN | SIRET | LEI | VAT | CRN | ORGNR | YTUNNUS | CIK | UID | KBO | KVK | REGISTER_ID
    value: str
    normalized_value: str
    country_code: str | None = None
    jurisdiction: str | None = None
    authority_id: str | None = None
    verified_official: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CompanyAddress:
    street: str | None = None
    postal_code: str | None = None
    city: str | None = None
    region: str | None = None
    country_code: str | None = None
    formatted: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CompanyOfficer:
    full_name: str
    role: str | None = None
    officer_type: str | None = None  # person | legal_entity
    is_current: bool | None = None
    resigned_at: str | None = None
    nationality: str | None = None
    source_provider: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FieldProvenance:
    field_name: str
    value: Any
    provider_id: str
    source_tier: str
    fetched_at: str
    official_confirmed: bool
    source_url: str | None = None
    freshness_status: str = "fresh"  # fresh | aging | stale | unknown
    conflicts_with: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class NormalizedCompany:
    provider_id: str
    source_tier: str
    fetched_at: str
    legal_name: str
    country_code: str | None = None
    jurisdiction: str | None = None
    trade_name: str | None = None
    former_names: list[str] = field(default_factory=list)
    registration_number: str | None = None
    legal_identifier: str | None = None
    identifiers: list[CompanyIdentifier] = field(default_factory=list)
    address: CompanyAddress | None = None
    legal_form: str | None = None
    activity_status: str | None = None  # active | inactive | ceased | insolvent | unknown
    raw_status: str | None = None
    creation_date: str | None = None
    closure_date: str | None = None
    officers: list[CompanyOfficer] = field(default_factory=list)
    representatives: list[CompanyOfficer] = field(default_factory=list)
    ownership_relations: list[dict[str, Any]] = field(default_factory=list)
    source_url: str | None = None
    source_updated_at: str | None = None
    raw_data_retained: bool = False
    raw_payload: dict[str, Any] | None = None
    missing_fields: list[str] = field(default_factory=list)
    provenance: list[FieldProvenance] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self, include_raw: bool = False) -> dict[str, Any]:
        data = {
            "provider_id": self.provider_id,
            "source_tier": self.source_tier,
            "fetched_at": self.fetched_at,
            "legal_name": self.legal_name,
            "trade_name": self.trade_name,
            "former_names": list(self.former_names),
            "country_code": self.country_code,
            "jurisdiction": self.jurisdiction,
            "registration_number": self.registration_number,
            "legal_identifier": self.legal_identifier,
            "identifiers": [i.to_dict() for i in self.identifiers],
            "address": self.address.to_dict() if self.address else None,
            "legal_form": self.legal_form,
            "activity_status": self.activity_status,
            "raw_status": self.raw_status,
            "creation_date": self.creation_date,
            "closure_date": self.closure_date,
            "officers": [o.to_dict() for o in self.officers],
            "representatives": [r.to_dict() for r in self.representatives],
            "ownership_relations": list(self.ownership_relations),
            "source_url": self.source_url,
            "source_updated_at": self.source_updated_at,
            "official_confirmation": self.source_tier in ("official_registry", "official_aggregator", "tax_validation"),
            "missing_fields": list(self.missing_fields),
            "provenance": [p.to_dict() for p in self.provenance],
            "warnings": list(self.warnings),
        }
        if include_raw and self.raw_data_retained and self.raw_payload is not None:
            data["raw_payload"] = self.raw_payload
        return data


@dataclass
class ProviderError:
    provider_id: str
    code: str  # unavailable | timeout | rate_limited | unauthorized | malformed_response | license_blocked | invalid_query | not_found
    message: str
    retryable: bool = False
    http_status: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ProviderStatus:
    provider_id: str
    status: str  # ok | empty | error | skipped | disabled | rate_limited
    result_count: int = 0
    latency_ms: int | None = None
    error: ProviderError | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "status": self.status,
            "result_count": self.result_count,
            "latency_ms": self.latency_ms,
            "error": self.error.to_dict() if self.error else None,
            "reason": self.reason,
        }


@dataclass
class SearchQuery:
    name: str | None = None
    country_code: str | None = None
    city: str | None = None
    postal_code: str | None = None
    official_id: str | None = None
    id_type: str | None = None
    vat_number: str | None = None
    limit: int = 10
    include_aggregators: bool = True

    def clean_limit(self) -> int:
        try:
            n = int(self.limit)
        except (TypeError, ValueError):
            n = 10
        return max(1, min(n, 25))


@dataclass
class SearchResult:
    query: dict[str, Any]
    companies: list[dict[str, Any]]
    provider_statuses: list[ProviderStatus]
    conflicts: list[dict[str, Any]]
    degraded: bool
    all_providers_unavailable: bool
    manual_fallback_recommended: bool
    message: str
    not_legal_certification: bool = True
    generated_at: str = field(default_factory=utcnow_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "companies": self.companies,
            "provider_statuses": [s.to_dict() for s in self.provider_statuses],
            "conflicts": self.conflicts,
            "degraded": self.degraded,
            "all_providers_unavailable": self.all_providers_unavailable,
            "manual_fallback_recommended": self.manual_fallback_recommended,
            "message": self.message,
            "not_legal_certification": self.not_legal_certification,
            "generated_at": self.generated_at,
        }
