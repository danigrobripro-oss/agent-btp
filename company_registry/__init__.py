"""Moteur international centralise de recherche et verification des entreprises.

Package pur Python (aucune dependance obligatoire hors stdlib) concu pour
agent-btp : registre des fournisseurs, connecteurs independants, orchestrateur,
normalisation, rapprochement explicable, detection de doublons, confiance /
provenance et evaluation d'autorite.
"""

from .authority import AuthorityCheckResult, evaluate_authority
from .connectors import (
    BaseCompanyConnector,
    CompaniesHouseConnector,
    EuViesVatConnector,
    FinlandPrhYtjConnector,
    FranceInpiRneConnector,
    FranceInseeSireneConnector,
    FranceRechercheEntreprisesConnector,
    GleifConnector,
    NorwayBrregConnector,
    OpenCorporatesConnector,
    UsSecEdgarConnector,
    build_default_connectors,
)
from .matching import (
    DuplicateAssessment,
    MatchDecision,
    cluster_and_merge,
    match_company_pair,
    resolve_duplicates,
)
from .models import (
    CompanyAddress,
    CompanyIdentifier,
    CompanyOfficer,
    FieldProvenance,
    NormalizedCompany,
    ProviderError,
    ProviderSpec,
    ProviderStatus,
    SearchQuery,
    SearchResult,
)
from .normalize import (
    canonicalize_identifier,
    normalize_country_code,
    normalize_legal_name,
    normalize_postal_code,
    validate_identifier_format,
)
from .orchestrator import CompanySearchOrchestrator, SimpleRateLimiter
from .providers import PROVIDER_REGISTRY, ProviderRegistry

__all__ = [
    "PROVIDER_REGISTRY",
    "AuthorityCheckResult",
    "BaseCompanyConnector",
    "CompaniesHouseConnector",
    "CompanyAddress",
    "CompanyIdentifier",
    "CompanyOfficer",
    "CompanySearchOrchestrator",
    "DuplicateAssessment",
    "EuViesVatConnector",
    "FieldProvenance",
    "FinlandPrhYtjConnector",
    "FranceInpiRneConnector",
    "FranceInseeSireneConnector",
    "FranceRechercheEntreprisesConnector",
    "GleifConnector",
    "MatchDecision",
    "NormalizedCompany",
    "NorwayBrregConnector",
    "OpenCorporatesConnector",
    "ProviderError",
    "ProviderRegistry",
    "ProviderSpec",
    "ProviderStatus",
    "SearchQuery",
    "SearchResult",
    "SimpleRateLimiter",
    "UsSecEdgarConnector",
    "build_default_connectors",
    "canonicalize_identifier",
    "cluster_and_merge",
    "evaluate_authority",
    "match_company_pair",
    "normalize_country_code",
    "normalize_legal_name",
    "normalize_postal_code",
    "resolve_duplicates",
    "validate_identifier_format",
]
