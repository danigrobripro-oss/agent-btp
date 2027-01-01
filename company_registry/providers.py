"""Registre central des fournisseurs internationaux de donnees d'entreprises.

Chaque entree distingue clairement :
- les registres officiels publics (official_registry),
- les agregateurs publics officiels (official_aggregator),
- les bases ouvertes internationales (open_aggregator),
- les services commerciaux (commercial_aggregator),
- les services de validation fiscale (tax_validation).

Aucune source commerciale n'est presentee comme open source ni comme une
confirmation officielle. Les connecteurs exigeant une licence commerciale
restent desactives par defaut jusqu'a validation explicite.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

from .models import ProviderSpec

EU_COUNTRIES: tuple[str, ...] = (
    "AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "ES", "FI", "FR",
    "GR", "HR", "HU", "IE", "IT", "LT", "LU", "LV", "MT", "NL", "PL",
    "PT", "RO", "SE", "SI", "SK",
)


PROVIDER_REGISTRY: tuple[ProviderSpec, ...] = (
    ProviderSpec(
        provider_id="fr_recherche_entreprises",
        name="API Recherche d'entreprises (DINUM / Annuaire des Entreprises)",
        category="official_aggregator",
        countries=("FR",),
        jurisdictions=("fr",),
        data_accessible=(
            "legal_name", "trade_name", "siren", "siret", "address",
            "legal_form", "activity_status", "creation_date", "officers",
            "naf", "rge", "update_dates_insee_rne",
        ),
        identifier_types=("SIREN", "SIRET"),
        access_mode="rest_json",
        base_url="https://recherche-entreprises.api.gouv.fr",
        docs_url="https://recherche-entreprises.api.gouv.fr/docs/",
        auth_mode="none",
        auth_env_vars=(),
        rate_limit_per_minute=300,  # ~7 req/s officieux; marge conservatrice
        terms_url="https://www.etalab.gouv.fr/licence-ouverte-open-licence/",
        license_name="Licence Ouverte v2.0 (Etalab)",
        is_open_source=True,
        commercial_reuse_allowed=True,
        commercial_reuse_notes="Reutilisation commerciale autorisee avec attribution de la source.",
        cost_model="free",
        default_enabled=True,
        priority=10,
        supports_name_search=True,
        supports_id_lookup=True,
        supports_raw_retention=True,
        notes="Agrege les donnees publiques INSEE Sirene, INPI RNE et RGE sans cle API.",
    ),
    ProviderSpec(
        provider_id="fr_inpi_rne",
        name="INPI — Registre National des Entreprises (RNE)",
        category="official_registry",
        countries=("FR",),
        jurisdictions=("fr",),
        data_accessible=(
            "legal_name", "siren", "address", "legal_form", "activity_status",
            "creation_date", "officers", "representatives", "filings",
        ),
        identifier_types=("SIREN",),
        access_mode="sso_rest",
        base_url="https://registre-national-entreprises.inpi.fr/api",
        docs_url="https://www.inpi.fr/acces-aux-donnees-du-rne",
        auth_mode="sso_token",
        auth_env_vars=("INPI_RNE_USERNAME", "INPI_RNE_PASSWORD"),
        rate_limit_per_minute=60,
        terms_url="https://www.inpi.fr/licence-ouverte",
        license_name="Licence Ouverte v2.0 (avec compte e-procedures INPI)",
        is_open_source=False,
        commercial_reuse_allowed=True,
        commercial_reuse_notes="Compte INPI requis; respecter les conditions de diffusion des donnees personnelles des dirigeants.",
        cost_model="free",
        default_enabled=False,
        priority=12,
        supports_name_search=True,
        supports_id_lookup=True,
        supports_raw_retention=False,
    ),
    ProviderSpec(
        provider_id="fr_insee_sirene",
        name="INSEE — API Sirene v3.11",
        category="official_registry",
        countries=("FR",),
        jurisdictions=("fr",),
        data_accessible=(
            "legal_name", "trade_name", "siren", "siret", "address",
            "legal_form", "activity_status", "creation_date", "naf",
        ),
        identifier_types=("SIREN", "SIRET"),
        access_mode="rest_json",
        base_url="https://api.insee.fr/api-sirene/3.11",
        docs_url="https://www.sirene.fr/static-resources/documentation/v_sommaire_311.htm",
        auth_mode="api_key",
        auth_env_vars=("INSEE_SIRENE_API_KEY",),
        rate_limit_per_minute=30,
        terms_url="https://www.etalab.gouv.fr/licence-ouverte-open-licence/",
        license_name="Licence Ouverte v2.0 (Etalab)",
        is_open_source=False,
        commercial_reuse_allowed=True,
        commercial_reuse_notes="Attention aux unites non diffusibles (statut diffusion P).",
        cost_model="free",
        default_enabled=False,
        priority=15,
        supports_name_search=True,
        supports_id_lookup=True,
        supports_raw_retention=True,
    ),
    ProviderSpec(
        provider_id="no_brreg",
        name="Bronnoysundregistrene — Enhetsregisteret (Norvege)",
        category="official_registry",
        countries=("NO",),
        jurisdictions=("no",),
        data_accessible=(
            "legal_name", "former_names", "orgnr", "address", "legal_form",
            "activity_status", "insolvency_flags", "creation_date", "employees",
        ),
        identifier_types=("ORGNR",),
        access_mode="rest_json",
        base_url="https://data.brreg.no/enhetsregisteret/api",
        docs_url="https://data.brreg.no/enhetsregisteret/api/docs/index.html",
        auth_mode="none",
        auth_env_vars=(),
        rate_limit_per_minute=120,
        terms_url="https://data.norge.no/nlod/en/2.0",
        license_name="NLOD 2.0 (Norwegian Licence for Open Government Data)",
        is_open_source=False,
        commercial_reuse_allowed=True,
        commercial_reuse_notes="Reutilisation commerciale autorisee avec attribution.",
        cost_model="free",
        default_enabled=True,
        priority=10,
        supports_name_search=True,
        supports_id_lookup=True,
        supports_raw_retention=True,
    ),
    ProviderSpec(
        provider_id="fi_prh_ytj",
        name="PRH / YTJ Open Data API v3 (Finlande)",
        category="official_registry",
        countries=("FI",),
        jurisdictions=("fi",),
        data_accessible=(
            "legal_name", "former_names", "business_id", "address",
            "legal_form", "activity_status", "registration_date",
        ),
        identifier_types=("YTUNNUS",),
        access_mode="rest_json",
        base_url="https://avoindata.prh.fi/opendata-ytj-api/v3",
        docs_url="https://www.avoindata.fi/data/en/dataset/api-ytj-tiedot-kaupparekisteriin-merkityista-yrityksista",
        auth_mode="none",
        auth_env_vars=(),
        rate_limit_per_minute=120,
        terms_url="https://creativecommons.org/licenses/by/4.0/",
        license_name="CC BY 4.0",
        is_open_source=False,
        commercial_reuse_allowed=True,
        commercial_reuse_notes="Attribution PRH obligatoire; ne pas utiliser les logos officiels pour suggerer une approbation.",
        cost_model="free",
        default_enabled=True,
        priority=10,
        supports_name_search=True,
        supports_id_lookup=True,
        supports_raw_retention=True,
    ),
    ProviderSpec(
        provider_id="gb_companies_house",
        name="UK Companies House REST API",
        category="official_registry",
        countries=("GB",),
        jurisdictions=("gb",),
        data_accessible=(
            "legal_name", "crn", "address", "legal_form", "activity_status",
            "creation_date", "officers", "filings", "psc",
        ),
        identifier_types=("CRN",),
        access_mode="rest_json",
        base_url="https://api.company-information.service.gov.uk",
        docs_url="https://developer-specs.company-information.service.gov.uk/",
        auth_mode="basic_api_key",
        auth_env_vars=("COMPANIES_HOUSE_API_KEY",),
        rate_limit_per_minute=120,  # 600 req / 5 min officiel
        terms_url="https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/",
        license_name="Open Government Licence v3.0 (OGL)",
        is_open_source=False,
        commercial_reuse_allowed=True,
        commercial_reuse_notes="Reutilisation commerciale autorisee sous licence OGL v3.0.",
        cost_model="free",
        default_enabled=False,
        priority=10,
        supports_name_search=True,
        supports_id_lookup=True,
        supports_raw_retention=True,
    ),
    ProviderSpec(
        provider_id="us_sec_edgar",
        name="US SEC EDGAR API",
        category="official_registry",
        countries=("US",),
        jurisdictions=("us",),
        data_accessible=("legal_name", "cik", "tickers", "filings", "address"),
        identifier_types=("CIK",),
        access_mode="rest_json",
        base_url="https://data.sec.gov",
        docs_url="https://www.sec.gov/edgar/sec-api-documentation",
        auth_mode="user_agent",
        auth_env_vars=("SEC_EDGAR_USER_AGENT",),
        rate_limit_per_minute=300,  # max 10 req/s officiel
        terms_url="https://www.sec.gov/privacy.htm#dissemination",
        license_name="US Public Domain (societes cotees / filers SEC uniquement)",
        is_open_source=False,
        commercial_reuse_allowed=True,
        commercial_reuse_notes="Header User-Agent nominatif obligatoire. Couvre uniquement les emetteurs SEC, pas toutes les PME US.",
        cost_model="free",
        default_enabled=False,
        priority=25,
        supports_name_search=False,
        supports_id_lookup=True,
        supports_raw_retention=True,
    ),
    ProviderSpec(
        provider_id="eu_vies_vat",
        name="Commission europeenne — VIES VAT REST API",
        category="tax_validation",
        countries=EU_COUNTRIES,
        jurisdictions=tuple(c.lower() for c in EU_COUNTRIES),
        data_accessible=("vat_valid", "legal_name", "address"),
        identifier_types=("VAT",),
        access_mode="rest_json",
        base_url="https://ec.europa.eu/taxation_customs/vies/rest-api",
        docs_url="https://ec.europa.eu/taxation_customs/vies/",
        auth_mode="none",
        auth_env_vars=(),
        rate_limit_per_minute=30,
        terms_url="https://ec.europa.eu/info/legal-notice_en",
        license_name="EU Institutional Reuse Policy",
        is_open_source=False,
        commercial_reuse_allowed=True,
        commercial_reuse_notes="Validation TVA uniquement (ne permet pas la recherche par nom).",
        cost_model="free",
        default_enabled=True,
        priority=20,
        supports_name_search=False,
        supports_id_lookup=True,
        supports_raw_retention=False,
    ),
    ProviderSpec(
        provider_id="gleif_v1",
        name="GLEIF — Global LEI Index API v1",
        category="open_aggregator",
        countries=("*",),
        jurisdictions=("*",),
        data_accessible=(
            "lei", "legal_name", "other_names", "transliterated_names",
            "legal_address", "headquarters_address", "registration_authority",
            "registered_as", "status", "creation_date", "relationships_level2",
        ),
        identifier_types=("LEI", "REGISTER_ID"),
        access_mode="rest_json",
        base_url="https://api.gleif.org/api/v1",
        docs_url="https://www.gleif.org/en/lei-data/gleif-api",
        auth_mode="none",
        auth_env_vars=(),
        rate_limit_per_minute=60,
        terms_url="https://www.gleif.org/en/meta/lei-data-terms-of-use",
        license_name="CC0 1.0 Universal (Public Domain Dedication)",
        is_open_source=False,  # Donnees ouvertes CC0, pas un logiciel open source
        commercial_reuse_allowed=True,
        commercial_reuse_notes="Reutilisation commerciale libre sous CC0. Toutes les entreprises n'ont pas de LEI.",
        cost_model="free",
        default_enabled=True,
        priority=40,
        supports_name_search=True,
        supports_id_lookup=True,
        supports_raw_retention=True,
        notes="Excellente source mondiale complementaire; inclut souvent registeredAt/registeredAs vers le registre national.",
    ),
    ProviderSpec(
        provider_id="opencorporates_v04",
        name="OpenCorporates API v0.4",
        category="commercial_aggregator",
        countries=("*",),
        jurisdictions=("*",),
        data_accessible=(
            "legal_name", "former_names", "company_number", "jurisdiction",
            "address", "legal_form", "activity_status", "creation_date", "officers",
        ),
        identifier_types=("REGISTER_ID",),
        access_mode="rest_json",
        base_url="https://api.opencorporates.com/v0.4",
        docs_url="https://api.opencorporates.com/documentation/API-Reference",
        auth_mode="commercial_token",
        auth_env_vars=("OPENCORPORATES_API_TOKEN",),
        rate_limit_per_minute=60,
        terms_url="https://opencorporates.com/legal-information/",
        license_name="Commercial License / Public-Benefit Share-Alike (incompatible commercial sans contrat)",
        is_open_source=False,
        commercial_reuse_allowed=False,  # Requiert explicitement un contrat commercial
        commercial_reuse_notes=(
            "NE PAS utiliser un token gratuit public-benefit dans un produit commercial. "
            "N'est active que si OPENCORPORATES_COMMERCIAL_LICENSE=true et OPENCORPORATES_API_TOKEN sont definis."
        ),
        cost_model="paid_subscription",
        default_enabled=False,
        priority=60,
        supports_name_search=True,
        supports_id_lookup=True,
        supports_raw_retention=False,
        license_gate_env_var="OPENCORPORATES_COMMERCIAL_LICENSE",
        notes="Agregateur commercial : un resultat OpenCorporates ne constitue JAMAIS une confirmation officielle.",
    ),
    # Entrees catalogue etudiees mais non activees automatiquement
    ProviderSpec(
        provider_id="ch_zefix",
        name="Suisse — Zefix REST API (OFJ)",
        category="official_registry",
        countries=("CH",),
        jurisdictions=("ch",),
        data_accessible=("legal_name", "uid", "ehraid", "address", "legal_form", "status"),
        identifier_types=("UID",),
        access_mode="rest_json",
        base_url="https://www.zefix.admin.ch/ZefixPublicREST/api/v1",
        docs_url="https://www.zefix.admin.ch/ZefixPublicREST/swagger-ui/index.html",
        auth_mode="basic_api_key",
        auth_env_vars=("ZEFIX_USERNAME", "ZEFIX_PASSWORD"),
        rate_limit_per_minute=60,
        terms_url="https://www.zefix.ch/fr/search/entity/welcome",
        license_name="Donnees publiques federales suisses (acces sur demande)",
        is_open_source=False,
        commercial_reuse_allowed=True,
        commercial_reuse_notes="Identifiants a demander a zefix@bj.admin.ch.",
        cost_model="free",
        default_enabled=False,
        priority=10,
        supports_raw_retention=False,
        notes="Catalogue uniquement — connecteur a activer apres reception des identifiants Zefix.",
    ),
    ProviderSpec(
        provider_id="nl_kvk",
        name="Pays-Bas — KVK Handelsregister API",
        category="official_registry",
        countries=("NL",),
        jurisdictions=("nl",),
        data_accessible=("legal_name", "kvk_number", "address", "status"),
        identifier_types=("KVK",),
        access_mode="rest_json",
        base_url="https://api.kvk.nl/api",
        docs_url="https://developers.kvk.nl/",
        auth_mode="api_key",
        auth_env_vars=("KVK_API_KEY",),
        rate_limit_per_minute=60,
        terms_url="https://www.kvk.nl/en/disclaimer/",
        license_name="Abonnement commercial KVK (sandbox gratuite)",
        is_open_source=False,
        commercial_reuse_allowed=False,
        commercial_reuse_notes="Requiert un contrat payant KVK en production (frais mensuels + cout par requete).",
        cost_model="paid_subscription",
        default_enabled=False,
        priority=15,
        supports_raw_retention=False,
        license_gate_env_var="KVK_COMMERCIAL_LICENSE",
        notes="Catalogue uniquement — ne pas activer sans abonnement KVK valide.",
    ),
    ProviderSpec(
        provider_id="be_kbo_cbe",
        name="Belgique — KBO/BCE Open Data (SPF Economie)",
        category="official_registry",
        countries=("BE",),
        jurisdictions=("be",),
        data_accessible=("legal_name", "kbo_number", "address", "legal_form", "status"),
        identifier_types=("KBO",),
        access_mode="bulk_sftp",
        base_url="https://economie.fgov.be",
        docs_url="https://economie.fgov.be/en/themes/enterprises/crossroads-bank-enterprises/services-everyone/public-data-available-reuse/cbe-open-data",
        auth_mode="api_key",
        auth_env_vars=("KBO_SFTP_USER",),
        rate_limit_per_minute=1,
        terms_url="https://data.gov.be/en/terms-of-use",
        license_name="Licence Open Data belge (prospection directe interdite)",
        is_open_source=False,
        commercial_reuse_allowed=True,
        commercial_reuse_notes="Acces officiel via fichiers bulk SFTP (pas d'API REST live publique). Prospection directe interdite.",
        cost_model="free",
        default_enabled=False,
        priority=15,
        supports_name_search=False,
        supports_id_lookup=False,
        supports_raw_retention=False,
        notes="Catalogue uniquement — necessite un pipeline d'import SFTP mensuel ou un fournisseur commercial autorise.",
    ),
)


class ProviderRegistry:
    """Catalogue central interrogeable par pays, type d'identifiant et etat."""

    def __init__(self, specs: tuple[ProviderSpec, ...] = PROVIDER_REGISTRY):
        self._specs: dict[str, ProviderSpec] = {s.provider_id: s for s in specs}

    def all(self) -> list[ProviderSpec]:
        return sorted(self._specs.values(), key=lambda s: (s.priority, s.provider_id))

    def get(self, provider_id: str) -> ProviderSpec | None:
        return self._specs.get(provider_id)

    def is_enabled(
        self,
        provider_id: str,
        env: Mapping[str, str] | None = None,
    ) -> tuple[bool, str | None]:
        """Determine si un fournisseur peut etre interroge dans cet environnement."""
        spec = self.get(provider_id)
        if spec is None:
            return False, "provider_unknown"
        env = env if env is not None else os.environ

        if spec.license_gate_env_var:
            flag = str(env.get(spec.license_gate_env_var, "")).strip().lower()
            if flag != "true":
                return False, f"commercial_license_not_confirmed:{spec.license_gate_env_var}"

        for env_var in spec.auth_env_vars:
            if not str(env.get(env_var, "")).strip():
                return False, f"missing_env:{env_var}"

        if spec.access_mode == "bulk_sftp":
            return False, "bulk_only_no_live_api"

        return True, None

    def select_for_query(
        self,
        *,
        country_code: str | None = None,
        id_type: str | None = None,
        has_name: bool = False,
        has_official_id: bool = False,
        include_aggregators: bool = True,
        env: Mapping[str, str] | None = None,
    ) -> tuple[list[ProviderSpec], list[tuple[ProviderSpec, str]]]:
        """Retourne (selectionnes, ignores_avec_motif) tries par priorite."""
        cc = country_code.upper() if country_code else None
        selected: list[ProviderSpec] = []
        skipped: list[tuple[ProviderSpec, str]] = []

        for spec in self.all():
            if cc and "*" not in spec.countries and cc not in spec.countries:
                continue
            if not include_aggregators and spec.category in ("open_aggregator", "commercial_aggregator"):
                skipped.append((spec, "aggregators_excluded"))
                continue
            if id_type and id_type.upper() not in spec.identifier_types and "REGISTER_ID" not in spec.identifier_types:
                continue
            if has_official_id and not has_name and not spec.supports_id_lookup:
                skipped.append((spec, "id_lookup_not_supported"))
                continue
            if has_name and not has_official_id and not spec.supports_name_search:
                skipped.append((spec, "name_search_not_supported"))
                continue
            enabled, reason = self.is_enabled(spec.provider_id, env=env)
            if not enabled:
                skipped.append((spec, reason or "disabled"))
                continue
            selected.append(spec)

        return selected, skipped

    def public_catalog(self, env: Mapping[str, str] | None = None) -> list[dict]:
        """Catalogue public avec etat de disponibilite sans exposer de secrets."""
        items = []
        for spec in self.all():
            enabled, reason = self.is_enabled(spec.provider_id, env=env)
            entry = spec.to_public_dict()
            entry["available"] = enabled
            entry["unavailable_reason"] = None if enabled else reason
            items.append(entry)
        return items
