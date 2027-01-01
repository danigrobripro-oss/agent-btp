"""Connecteurs independants et isoles pour les registres et fournisseurs.

Chaque connecteur :
- utilise exclusivement des endpoints documentes officiellement,
- accepte un transport HTTP injectable pour les tests sans reseau,
- gere proprement les erreurs (timeout, 401/403, 429, 5xx, JSON malforme),
- normalise sans jamais inventer de donnees absentes,
- renseigne la provenance exacte, le niveau officiel et la date de consultation.
"""

from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

from .models import (
    CompanyAddress,
    CompanyIdentifier,
    CompanyOfficer,
    FieldProvenance,
    NormalizedCompany,
    ProviderError,
    ProviderSpec,
    SearchQuery,
    utcnow_iso,
)
from .normalize import canonicalize_identifier, normalize_country_code
from .providers import PROVIDER_REGISTRY, ProviderRegistry

HttpGetFn = Callable[[str, dict[str, str], float], tuple[int, dict[str, str], bytes]]
HttpPostFn = Callable[[str, dict[str, str], bytes, float], tuple[int, dict[str, str], bytes]]


class ConnectorRequestError(Exception):
    def __init__(self, error: ProviderError):
        super().__init__(error.message)
        self.error = error


def default_http_get(url: str, headers: dict[str, str], timeout: float) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read() if hasattr(exc, "read") else b""
        return int(exc.code), {k.lower(): v for k, v in (exc.headers or {}).items()}, body
    except TimeoutError as exc:
        raise TimeoutError(str(exc)) from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise TimeoutError(str(exc.reason)) from exc
        raise ConnectionError(str(exc.reason)) from exc


def default_http_post(
    url: str,
    headers: dict[str, str],
    body: bytes,
    timeout: float,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        data = exc.read() if hasattr(exc, "read") else b""
        return int(exc.code), {k.lower(): v for k, v in (exc.headers or {}).items()}, data
    except TimeoutError as exc:
        raise TimeoutError(str(exc)) from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise TimeoutError(str(exc.reason)) from exc
        raise ConnectionError(str(exc.reason)) from exc


def _build_provenance(
    spec: ProviderSpec,
    fetched_at: str,
    source_url: str | None,
    fields: dict[str, Any],
) -> list[FieldProvenance]:
    official = spec.category in ("official_registry", "official_aggregator", "tax_validation")
    out: list[FieldProvenance] = []
    for name, value in fields.items():
        if value is None or value == "" or value == []:
            continue
        out.append(
            FieldProvenance(
                field_name=name,
                value=value,
                provider_id=spec.provider_id,
                source_tier=spec.category,
                fetched_at=fetched_at,
                official_confirmed=official,
                source_url=source_url,
            )
        )
    return out


class BaseCompanyConnector:
    provider_id: str = ""

    def __init__(
        self,
        spec: ProviderSpec,
        *,
        http_get: HttpGetFn | None = None,
        http_post: HttpPostFn | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float = 8.0,
    ):
        self.spec = spec
        self.http_get = http_get or default_http_get
        self.http_post = http_post or default_http_post
        self.env = env if env is not None else os.environ
        self.timeout = timeout

    def _base_headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "User-Agent": "BatiSwift-CompanyEngine/1.0 (+https://batiswift.com)",
        }

    def _fetch_json(self, url: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
        req_headers = self._base_headers()
        if headers:
            req_headers.update(headers)
        try:
            status, _resp_headers, raw = self.http_get(url, req_headers, self.timeout)
        except TimeoutError:
            raise ConnectorRequestError(
                ProviderError(self.spec.provider_id, "timeout", "Delai d'attente depasse.", retryable=True)
            )
        except OSError as exc:
            raise ConnectorRequestError(
                ProviderError(self.spec.provider_id, "unavailable", f"Fournisseur inaccessible: {exc}", retryable=True)
            ) from exc

        if status == 404:
            return {}
        if status in (401, 403):
            raise ConnectorRequestError(
                ProviderError(
                    self.spec.provider_id,
                    "unauthorized",
                    "Authentification refusee par le fournisseur.",
                    retryable=False,
                    http_status=status,
                )
            )
        if status == 429:
            raise ConnectorRequestError(
                ProviderError(
                    self.spec.provider_id,
                    "rate_limited",
                    "Quota de requetes depasse chez le fournisseur.",
                    retryable=True,
                    http_status=status,
                )
            )
        if status >= 500:
            raise ConnectorRequestError(
                ProviderError(
                    self.spec.provider_id,
                    "unavailable",
                    f"Erreur serveur fournisseur (HTTP {status}).",
                    retryable=True,
                    http_status=status,
                )
            )
        if status < 200 or status >= 300:
            raise ConnectorRequestError(
                ProviderError(
                    self.spec.provider_id,
                    "unavailable",
                    f"Reponse HTTP inattendue ({status}).",
                    retryable=False,
                    http_status=status,
                )
            )
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ConnectorRequestError(
                ProviderError(
                    self.spec.provider_id,
                    "malformed_response",
                    "Reponse JSON malformee.",
                    retryable=False,
                    http_status=status,
                )
            )
        if not isinstance(parsed, dict):
            raise ConnectorRequestError(
                ProviderError(
                    self.spec.provider_id,
                    "malformed_response",
                    "Reponse JSON inattendue (objet attendu).",
                    retryable=False,
                    http_status=status,
                )
            )
        return parsed

    def _compute_missing_fields(self, rec: NormalizedCompany) -> list[str]:
        missing: list[str] = []
        if not rec.legal_name:
            missing.append("legal_name")
        if not rec.registration_number and not rec.legal_identifier:
            missing.append("registration_number")
        if not rec.address or not (rec.address.city or rec.address.formatted):
            missing.append("address")
        if not rec.activity_status or rec.activity_status == "unknown":
            missing.append("activity_status")
        if not rec.officers:
            missing.append("officers")
        if not rec.creation_date:
            missing.append("creation_date")
        return missing

    def search(self, query: SearchQuery) -> list[NormalizedCompany]:
        raise NotImplementedError


class FranceRechercheEntreprisesConnector(BaseCompanyConnector):
    """France DINUM — https://recherche-entreprises.api.gouv.fr/search (open, sans cle)."""

    provider_id = "fr_recherche_entreprises"

    def search(self, query: SearchQuery) -> list[NormalizedCompany]:
        terms = query.official_id or query.name
        if not terms:
            return []
        params: dict[str, Any] = {"q": terms, "per_page": min(query.clean_limit(), 25)}
        if query.postal_code:
            params["code_postal"] = query.postal_code.strip()
        url = f"{self.spec.base_url}/search?{urllib.parse.urlencode(params)}"
        payload = self._fetch_json(url)
        results = payload.get("results") or []
        if not isinstance(results, list):
            raise ConnectorRequestError(
                ProviderError(self.spec.provider_id, "malformed_response", "Champ results invalide.")
            )
        fetched_at = utcnow_iso()
        companies: list[NormalizedCompany] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            siren = str(item.get("siren") or "").strip()
            siege = item.get("siege") or {}
            siret = str(siege.get("siret") or "").strip()
            legal_name = str(item.get("nom_raison_sociale") or item.get("nom_complet") or "").strip()
            if not legal_name:
                continue
            identifiers: list[CompanyIdentifier] = []
            if siren:
                identifiers.append(
                    CompanyIdentifier("SIREN", siren, canonicalize_identifier(siren, "SIREN"), "FR", "fr", "INSEE/INPI", True)
                )
            if siret:
                identifiers.append(
                    CompanyIdentifier("SIRET", siret, canonicalize_identifier(siret, "SIRET"), "FR", "fr", "INSEE", True)
                )
            raw_status = str(item.get("etat_administratif") or "").upper()
            activity = {"A": "active", "C": "ceased"}.get(raw_status, "unknown")
            officers: list[CompanyOfficer] = []
            for d in item.get("dirigeants") or []:
                if not isinstance(d, dict):
                    continue
                if d.get("type_dirigeant") == "personne morale":
                    full_name = str(d.get("denomination") or "").strip()
                    o_type = "legal_entity"
                else:
                    full_name = " ".join(x for x in [d.get("prenoms"), d.get("nom")] if x).strip()
                    o_type = "person"
                if full_name:
                    officers.append(
                        CompanyOfficer(
                            full_name=full_name,
                            role=d.get("qualite"),
                            officer_type=o_type,
                            is_current=not bool(d.get("date_demission")),
                            resigned_at=d.get("date_demission"),
                            nationality=d.get("nationalite"),
                            source_provider=self.spec.provider_id,
                        )
                    )
            addr = CompanyAddress(
                street=" ".join(
                    str(x).strip()
                    for x in [siege.get("numero_voie"), siege.get("type_voie"), siege.get("libelle_voie")]
                    if x
                ) or None,
                postal_code=siege.get("code_postal"),
                city=siege.get("libelle_commune"),
                region=siege.get("region"),
                country_code="FR",
                formatted=siege.get("adresse") or siege.get("geo_adresse"),
            )
            source_url = f"https://annuaire-entreprises.data.gouv.fr/entreprise/{siren}" if siren else None
            rec = NormalizedCompany(
                provider_id=self.spec.provider_id,
                source_tier=self.spec.category,
                fetched_at=fetched_at,
                legal_name=legal_name,
                trade_name=siege.get("nom_commercial") or None,
                country_code="FR",
                jurisdiction="fr",
                registration_number=siren or None,
                identifiers=identifiers,
                address=addr,
                legal_form=str(item.get("nature_juridique") or "") or None,
                activity_status=activity,
                raw_status=raw_status or None,
                creation_date=item.get("date_creation"),
                closure_date=item.get("date_fermeture"),
                officers=officers,
                source_url=source_url,
                source_updated_at=item.get("date_mise_a_jour_rne") or item.get("date_mise_a_jour_insee") or item.get("date_mise_a_jour"),
                raw_data_retained=self.spec.supports_raw_retention,
                raw_payload=item if self.spec.supports_raw_retention else None,
            )
            rec.missing_fields = self._compute_missing_fields(rec)
            rec.provenance = _build_provenance(
                self.spec,
                fetched_at,
                source_url,
                {
                    "legal_name": rec.legal_name,
                    "registration_number": rec.registration_number,
                    "activity_status": rec.activity_status,
                    "address": addr.formatted,
                },
            )
            companies.append(rec)
        return companies


class GleifConnector(BaseCompanyConnector):
    """GLEIF Global LEI Index API v1 — CC0 1.0 Public Domain (sans cle)."""

    provider_id = "gleif_v1"

    def search(self, query: SearchQuery) -> list[NormalizedCompany]:
        page_size = min(query.clean_limit(), 20)
        if query.official_id and (query.id_type or "").upper() == "LEI":
            lei = canonicalize_identifier(query.official_id, "LEI")
            url = f"{self.spec.base_url}/lei-records?filter[lei]={urllib.parse.quote(lei)}&page[size]={page_size}"
        else:
            term = query.name or query.official_id
            if not term:
                return []
            params = {
                "filter[fulltext]": term,
                "page[size]": str(page_size),
            }
            if query.country_code:
                params["filter[entity.legalAddress.country]"] = query.country_code.upper()
            url = f"{self.spec.base_url}/lei-records?{urllib.parse.urlencode(params)}"

        payload = self._fetch_json(url)
        rows = payload.get("data") or []
        if not isinstance(rows, list):
            raise ConnectorRequestError(
                ProviderError(self.spec.provider_id, "malformed_response", "Champ data GLEIF invalide.")
            )
        fetched_at = utcnow_iso()
        companies: list[NormalizedCompany] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            attrs = row.get("attributes") or {}
            entity = attrs.get("entity") or {}
            registration = attrs.get("registration") or {}
            lei = str(attrs.get("lei") or row.get("id") or "").strip()
            legal_name_obj = entity.get("legalName") or {}
            legal_name = str(legal_name_obj.get("name") or "").strip()
            if not legal_name:
                continue
            legal_addr = entity.get("legalAddress") or {}
            cc = normalize_country_code(legal_addr.get("country") or entity.get("jurisdiction"))
            identifiers: list[CompanyIdentifier] = []
            if lei:
                identifiers.append(CompanyIdentifier("LEI", lei, lei.upper(), cc, entity.get("jurisdiction"), "GLEIF", False))
            reg_as = str(entity.get("registeredAs") or "").strip()
            reg_at = entity.get("registeredAt") or {}
            if reg_as:
                identifiers.append(
                    CompanyIdentifier(
                        "REGISTER_ID",
                        reg_as,
                        canonicalize_identifier(reg_as),
                        cc,
                        entity.get("jurisdiction"),
                        reg_at.get("id") if isinstance(reg_at, dict) else None,
                        False,
                    )
                )
            other_names = [
                str(o.get("name")).strip()
                for o in (entity.get("otherNames") or []) + (entity.get("transliteratedOtherNames") or [])
                if isinstance(o, dict) and o.get("name")
            ]
            raw_status = str(entity.get("status") or "").upper()
            activity = {"ACTIVE": "active", "INACTIVE": "inactive"}.get(raw_status, "unknown")
            street_lines = legal_addr.get("addressLines") or []
            street = ", ".join(str(x) for x in street_lines if x) or None
            addr = CompanyAddress(
                street=street,
                postal_code=legal_addr.get("postalCode"),
                city=legal_addr.get("city"),
                region=legal_addr.get("region"),
                country_code=cc,
                formatted=", ".join(x for x in [street, legal_addr.get("postalCode"), legal_addr.get("city"), cc] if x) or None,
            )
            source_url = f"https://search.gleif.org/#/record/{lei}" if lei else None
            rec = NormalizedCompany(
                provider_id=self.spec.provider_id,
                source_tier=self.spec.category,
                fetched_at=fetched_at,
                legal_name=legal_name,
                former_names=other_names,
                country_code=cc,
                jurisdiction=(entity.get("jurisdiction") or "").lower() or None,
                registration_number=reg_as or None,
                legal_identifier=lei or None,
                identifiers=identifiers,
                address=addr,
                legal_form=(entity.get("legalForm") or {}).get("id") if isinstance(entity.get("legalForm"), dict) else None,
                activity_status=activity,
                raw_status=raw_status or None,
                creation_date=entity.get("creationDate"),
                source_url=source_url,
                source_updated_at=registration.get("lastUpdateDate"),
                raw_data_retained=self.spec.supports_raw_retention,
                raw_payload=row if self.spec.supports_raw_retention else None,
                warnings=["gleif_is_open_aggregator_not_primary_registry"],
            )
            rec.missing_fields = self._compute_missing_fields(rec)
            rec.provenance = _build_provenance(
                self.spec,
                fetched_at,
                source_url,
                {
                    "legal_name": rec.legal_name,
                    "legal_identifier": rec.legal_identifier,
                    "registration_number": rec.registration_number,
                    "activity_status": rec.activity_status,
                },
            )
            companies.append(rec)
        return companies


class NorwayBrregConnector(BaseCompanyConnector):
    """Norvege — Bronnoysundregistrene Enhetsregisteret (NLOD 2.0, sans cle)."""

    provider_id = "no_brreg"

    def search(self, query: SearchQuery) -> list[NormalizedCompany]:
        fetched_at = utcnow_iso()
        if query.official_id:
            orgnr = canonicalize_identifier(query.official_id, "ORGNR")
            url = f"{self.spec.base_url}/enheter/{urllib.parse.quote(orgnr)}"
            payload = self._fetch_json(url)
            rows = [payload] if payload else []
        elif query.name:
            params = {"navn": query.name, "size": str(min(query.clean_limit(), 20))}
            url = f"{self.spec.base_url}/enheter?{urllib.parse.urlencode(params)}"
            payload = self._fetch_json(url)
            rows = ((payload.get("_embedded") or {}).get("enheter")) or []
        else:
            return []

        companies: list[NormalizedCompany] = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            orgnr = str(item.get("organisasjonsnummer") or "").strip()
            name = str(item.get("navn") or "").strip()
            if not name:
                continue
            fa = item.get("forretningsadresse") or {}
            street_lines = fa.get("adresse") or []
            street = ", ".join(str(x) for x in street_lines if x) or None
            addr = CompanyAddress(
                street=street,
                postal_code=fa.get("postnummer"),
                city=fa.get("poststed"),
                country_code="NO",
                formatted=", ".join(x for x in [street, fa.get("postnummer"), fa.get("poststed"), "NO"] if x) or None,
            )
            is_bankrupt = bool(item.get("konkurs"))
            is_deleted = bool(item.get("slettedato"))
            activity = "insolvent" if is_bankrupt else ("ceased" if is_deleted else "active")
            form = (item.get("organisasjonsform") or {}).get("kode") if isinstance(item.get("organisasjonsform"), dict) else None
            former_names = [str(n) for n in (item.get("historiskeNavn") or []) if n]
            source_url = f"https://virksomhet.brreg.no/nb/oppslag/enheter/{orgnr}" if orgnr else None
            identifiers = [CompanyIdentifier("ORGNR", orgnr, orgnr, "NO", "no", "BRREG", True)] if orgnr else []
            rec = NormalizedCompany(
                provider_id=self.spec.provider_id,
                source_tier=self.spec.category,
                fetched_at=fetched_at,
                legal_name=name,
                former_names=former_names,
                country_code="NO",
                jurisdiction="no",
                registration_number=orgnr or None,
                identifiers=identifiers,
                address=addr,
                legal_form=form,
                activity_status=activity,
                raw_status="konkurs" if is_bankrupt else ("slettet" if is_deleted else "registrert"),
                creation_date=item.get("stiftelsesdato") or item.get("registreringsdatoEnhetsregisteret"),
                closure_date=item.get("slettedato"),
                source_url=source_url,
                raw_data_retained=True,
                raw_payload=item,
            )
            rec.missing_fields = self._compute_missing_fields(rec)
            rec.provenance = _build_provenance(
                self.spec,
                fetched_at,
                source_url,
                {"legal_name": rec.legal_name, "registration_number": orgnr, "activity_status": activity},
            )
            companies.append(rec)
        return companies


class FinlandPrhYtjConnector(BaseCompanyConnector):
    """Finlande — PRH / YTJ Open Data API v3 (CC BY 4.0, sans cle)."""

    provider_id = "fi_prh_ytj"

    def search(self, query: SearchQuery) -> list[NormalizedCompany]:
        params: dict[str, str] = {}
        if query.official_id:
            params["businessId"] = query.official_id.strip()
        elif query.name:
            params["name"] = query.name.strip()
        else:
            return []
        url = f"{self.spec.base_url}/companies?{urllib.parse.urlencode(params)}"
        payload = self._fetch_json(url)
        rows = payload.get("companies") or []
        if not isinstance(rows, list):
            raise ConnectorRequestError(
                ProviderError(self.spec.provider_id, "malformed_response", "Champ companies PRH invalide.")
            )
        fetched_at = utcnow_iso()
        companies: list[NormalizedCompany] = []
        for item in rows[: query.clean_limit()]:
            if not isinstance(item, dict):
                continue
            bid = (item.get("businessId") or {}).get("value") if isinstance(item.get("businessId"), dict) else None
            names = item.get("names") or []
            active_names = [n.get("name") for n in names if isinstance(n, dict) and not n.get("endDate") and n.get("name")]
            historical_names = [n.get("name") for n in names if isinstance(n, dict) and n.get("endDate") and n.get("name")]
            legal_name = (active_names[0] if active_names else (historical_names[0] if historical_names else "")).strip()
            if not legal_name:
                continue
            addresses = item.get("addresses") or []
            addr_raw = addresses[0] if addresses and isinstance(addresses[0], dict) else {}
            post_offices = addr_raw.get("postOffices") or []
            city = post_offices[0].get("city") if post_offices and isinstance(post_offices[0], dict) else None
            street = " ".join(str(x) for x in [addr_raw.get("street"), addr_raw.get("buildingNumber")] if x) or None
            addr = CompanyAddress(
                street=street,
                postal_code=addr_raw.get("postCode"),
                city=city,
                country_code="FI",
                formatted=", ".join(x for x in [street, addr_raw.get("postCode"), city, "FI"] if x) or None,
            )
            forms = item.get("companyForms") or []
            legal_form = None
            if forms and isinstance(forms[0], dict):
                descs = forms[0].get("descriptions") or []
                en_desc = next((d.get("description") for d in descs if isinstance(d, dict) and d.get("languageCode") == "3"), None)
                legal_form = en_desc or (descs[0].get("description") if descs and isinstance(descs[0], dict) else None)
            end_date = item.get("endDate")
            activity = "ceased" if end_date else "active"
            source_url = f"https://tietopalvelu.ytj.fi/yritys/{bid}" if bid else None
            identifiers = [CompanyIdentifier("YTUNNUS", bid, bid, "FI", "fi", "PRH", True)] if bid else []
            rec = NormalizedCompany(
                provider_id=self.spec.provider_id,
                source_tier=self.spec.category,
                fetched_at=fetched_at,
                legal_name=legal_name,
                former_names=[n for n in historical_names if n != legal_name],
                country_code="FI",
                jurisdiction="fi",
                registration_number=bid,
                identifiers=identifiers,
                address=addr,
                legal_form=legal_form,
                activity_status=activity,
                raw_status=str(item.get("status") or ""),
                creation_date=item.get("registrationDate"),
                closure_date=end_date,
                source_url=source_url,
                source_updated_at=item.get("lastModified"),
                raw_data_retained=True,
                raw_payload=item,
            )
            rec.missing_fields = self._compute_missing_fields(rec)
            rec.provenance = _build_provenance(
                self.spec,
                fetched_at,
                source_url,
                {"legal_name": rec.legal_name, "registration_number": bid, "activity_status": activity},
            )
            companies.append(rec)
        return companies


class EuViesVatConnector(BaseCompanyConnector):
    """Commission europeenne VIES REST API (validation TVA uniquement)."""

    provider_id = "eu_vies_vat"

    def search(self, query: SearchQuery) -> list[NormalizedCompany]:
        raw_vat = query.vat_number or (query.official_id if (query.id_type or "").upper() == "VAT" else None)
        if not raw_vat:
            return []
        compact = canonicalize_identifier(raw_vat, "VAT")
        cc = normalize_country_code(query.country_code) or (compact[:2] if len(compact) >= 2 and compact[:2].isalpha() else None)
        if not cc or len(compact) < 4:
            return []
        vat_body = compact[2:] if compact.startswith(cc) else compact
        url = f"{self.spec.base_url}/ms/{urllib.parse.quote(cc)}/vat/{urllib.parse.quote(vat_body)}"
        payload = self._fetch_json(url)
        if not payload or payload.get("isValid") is False:
            return []
        fetched_at = utcnow_iso()
        name = str(payload.get("name") or "").strip()
        if not name or name == "---":
            name = f"VAT {cc}{vat_body}"
        raw_addr = payload.get("address")
        addr = CompanyAddress(country_code=cc, formatted=raw_addr if raw_addr and raw_addr != "---" else None)
        rec = NormalizedCompany(
            provider_id=self.spec.provider_id,
            source_tier=self.spec.category,
            fetched_at=fetched_at,
            legal_name=name,
            country_code=cc,
            jurisdiction=cc.lower(),
            identifiers=[CompanyIdentifier("VAT", f"{cc}{vat_body}", f"{cc}{vat_body}", cc, cc.lower(), "EU-VIES", True)],
            address=addr,
            activity_status="active" if payload.get("isValid") else "unknown",
            raw_status="valid" if payload.get("isValid") else "invalid",
            source_url="https://ec.europa.eu/taxation_customs/vies/",
            raw_data_retained=False,
        )
        rec.missing_fields = self._compute_missing_fields(rec)
        rec.provenance = _build_provenance(
            self.spec,
            fetched_at,
            rec.source_url,
            {"vat_number": f"{cc}{vat_body}", "legal_name": name},
        )
        return [rec]


class CompaniesHouseConnector(BaseCompanyConnector):
    """UK Companies House REST API (Basic Auth avec cle API obligatoire)."""

    provider_id = "gb_companies_house"

    def search(self, query: SearchQuery) -> list[NormalizedCompany]:
        api_key = str(self.env.get("COMPANIES_HOUSE_API_KEY", "")).strip()
        if not api_key:
            raise ConnectorRequestError(
                ProviderError(self.spec.provider_id, "unauthorized", "COMPANIES_HOUSE_API_KEY absent.")
            )
        token = base64.b64encode(f"{api_key}:".encode()).decode("ascii")
        headers = {"Authorization": f"Basic {token}"}
        fetched_at = utcnow_iso()

        if query.official_id:
            crn = canonicalize_identifier(query.official_id, "CRN")
            url = f"{self.spec.base_url}/company/{urllib.parse.quote(crn)}"
            payload = self._fetch_json(url, headers=headers)
            items = [payload] if payload else []
        elif query.name:
            params = {"q": query.name, "items_per_page": str(min(query.clean_limit(), 20))}
            url = f"{self.spec.base_url}/search/companies?{urllib.parse.urlencode(params)}"
            payload = self._fetch_json(url, headers=headers)
            items = payload.get("items") or []
        else:
            return []

        companies: list[NormalizedCompany] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            crn = str(item.get("company_number") or "").strip()
            name = str(item.get("company_name") or item.get("title") or "").strip()
            if not name:
                continue
            addr_raw = item.get("registered_office_address") or item.get("address") or {}
            street = ", ".join(str(x) for x in [addr_raw.get("address_line_1"), addr_raw.get("address_line_2")] if x) or None
            addr = CompanyAddress(
                street=street,
                postal_code=addr_raw.get("postal_code"),
                city=addr_raw.get("locality"),
                region=addr_raw.get("region"),
                country_code="GB",
                formatted=item.get("address_snippet"),
            )
            raw_status = str(item.get("company_status") or "").lower()
            activity = {"active": "active", "dissolved": "ceased", "liquidation": "insolvent"}.get(raw_status, "unknown")
            source_url = f"https://find-and-update.company-information.service.gov.uk/company/{crn}" if crn else None
            rec = NormalizedCompany(
                provider_id=self.spec.provider_id,
                source_tier=self.spec.category,
                fetched_at=fetched_at,
                legal_name=name,
                country_code="GB",
                jurisdiction="gb",
                registration_number=crn or None,
                identifiers=[CompanyIdentifier("CRN", crn, canonicalize_identifier(crn, "CRN"), "GB", "gb", "COMPANIES_HOUSE", True)] if crn else [],
                address=addr,
                legal_form=item.get("type") or item.get("company_type"),
                activity_status=activity,
                raw_status=raw_status or None,
                creation_date=item.get("date_of_creation"),
                closure_date=item.get("date_of_cessation"),
                source_url=source_url,
                raw_data_retained=True,
                raw_payload=item,
            )
            rec.missing_fields = self._compute_missing_fields(rec)
            rec.provenance = _build_provenance(
                self.spec,
                fetched_at,
                source_url,
                {"legal_name": name, "registration_number": crn, "activity_status": activity},
            )
            companies.append(rec)
        return companies


class FranceInseeSireneConnector(BaseCompanyConnector):
    """INSEE API Sirene v3.11 (cle API requise)."""

    provider_id = "fr_insee_sirene"

    def search(self, query: SearchQuery) -> list[NormalizedCompany]:
        api_key = str(self.env.get("INSEE_SIRENE_API_KEY", "")).strip()
        if not api_key:
            raise ConnectorRequestError(
                ProviderError(self.spec.provider_id, "unauthorized", "INSEE_SIRENE_API_KEY absent.")
            )
        headers = {"X-INSEE-Api-Key-Integration": api_key}
        fetched_at = utcnow_iso()
        if query.official_id:
            clean = canonicalize_identifier(query.official_id)
            if len(clean) == 14:
                url = f"{self.spec.base_url}/siret/{clean}"
                payload = self._fetch_json(url, headers=headers)
                etab = payload.get("etablissement") or {}
                ul = etab.get("uniteLegale") or {}
                units = [{"siren": etab.get("siren"), "uniteLegale": ul, "siret": etab.get("siret")}] if etab else []
            else:
                url = f"{self.spec.base_url}/siren/{clean}"
                payload = self._fetch_json(url, headers=headers)
                ul = payload.get("uniteLegale") or {}
                units = [ul] if ul else []
        elif query.name:
            q = f'denominationUniteLegale:"{query.name}"'
            url = f"{self.spec.base_url}/siren?{urllib.parse.urlencode({'q': q, 'nombre': str(min(query.clean_limit(), 20))})}"
            payload = self._fetch_json(url, headers=headers)
            units = payload.get("unitesLegales") or []
        else:
            return []

        companies: list[NormalizedCompany] = []
        for unit in units:
            if not isinstance(unit, dict):
                continue
            ul = unit.get("uniteLegale") if "uniteLegale" in unit else unit
            periodes = ul.get("periodesUniteLegale") or [{}]
            p0 = periodes[0] if isinstance(periodes[0], dict) else {}
            siren = str(unit.get("siren") or ul.get("siren") or "").strip()
            name = str(p0.get("denominationUniteLegale") or "").strip()
            if not name:
                continue
            etat = str(p0.get("etatAdministratifUniteLegale") or "").upper()
            activity = {"A": "active", "C": "ceased"}.get(etat, "unknown")
            ids = [CompanyIdentifier("SIREN", siren, siren, "FR", "fr", "INSEE", True)] if siren else []
            if unit.get("siret"):
                ids.append(CompanyIdentifier("SIRET", unit["siret"], unit["siret"], "FR", "fr", "INSEE", True))
            rec = NormalizedCompany(
                provider_id=self.spec.provider_id,
                source_tier=self.spec.category,
                fetched_at=fetched_at,
                legal_name=name,
                country_code="FR",
                jurisdiction="fr",
                registration_number=siren or None,
                identifiers=ids,
                legal_form=p0.get("categorieJuridiqueUniteLegale"),
                activity_status=activity,
                raw_status=etat or None,
                creation_date=ul.get("dateCreationUniteLegale"),
                source_updated_at=ul.get("dateDernierTraitementUniteLegale"),
                raw_data_retained=True,
                raw_payload=unit,
            )
            rec.missing_fields = self._compute_missing_fields(rec)
            rec.provenance = _build_provenance(
                self.spec, fetched_at, None, {"legal_name": name, "registration_number": siren, "activity_status": activity}
            )
            companies.append(rec)
        return companies


class FranceInpiRneConnector(BaseCompanyConnector):
    """INPI RNE (SSO POST /api/sso/login puis GET /api/companies)."""

    provider_id = "fr_inpi_rne"

    def _obtain_token(self) -> str:
        username = str(self.env.get("INPI_RNE_USERNAME", "")).strip()
        password = str(self.env.get("INPI_RNE_PASSWORD", "")).strip()
        if not username or not password:
            raise ConnectorRequestError(
                ProviderError(self.spec.provider_id, "unauthorized", "Identifiants INPI_RNE absents.")
            )
        login_url = f"{self.spec.base_url}/sso/login"
        body = json.dumps({"username": username, "password": password}).encode("utf-8")
        try:
            status, _hdrs, raw = self.http_post(
                login_url, {"Content-Type": "application/json", "Accept": "application/json"}, body, self.timeout
            )
        except OSError as exc:
            raise ConnectorRequestError(
                ProviderError(self.spec.provider_id, "unavailable", f"SSO INPI inaccessible: {exc}", retryable=True)
            ) from exc
        if status != 200:
            raise ConnectorRequestError(
                ProviderError(self.spec.provider_id, "unauthorized", f"Echec SSO INPI (HTTP {status}).", http_status=status)
            )
        try:
            token = json.loads(raw.decode("utf-8")).get("token")
        except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
            token = None
        if not token:
            raise ConnectorRequestError(
                ProviderError(self.spec.provider_id, "malformed_response", "Jeton SSO INPI absent.")
            )
        return str(token)

    def search(self, query: SearchQuery) -> list[NormalizedCompany]:
        token = self._obtain_token()
        headers = {"Authorization": f"Bearer {token}"}
        params: dict[str, str] = {}
        if query.official_id:
            params["siren[]"] = canonicalize_identifier(query.official_id, "SIREN")
        elif query.name:
            params["companyName"] = query.name.strip()
        else:
            return []
        url = f"{self.spec.base_url}/companies?{urllib.parse.urlencode(params)}"
        # L'API /companies renvoie parfois une liste JSON directement : on passe par http_get.
        try:
            status, _hdrs, raw = self.http_get(url, {**self._base_headers(), **headers}, self.timeout)
            if status != 200:
                raise ConnectorRequestError(
                    ProviderError(self.spec.provider_id, "unavailable" if status >= 500 else "unauthorized", f"HTTP {status}", http_status=status)
                )
            parsed = json.loads(raw.decode("utf-8"))
        except ConnectorRequestError:
            raise
        except OSError as exc:
            raise ConnectorRequestError(
                ProviderError(self.spec.provider_id, "unavailable", str(exc), retryable=True)
            ) from exc
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ConnectorRequestError(
                ProviderError(self.spec.provider_id, "malformed_response", str(exc))
            ) from exc

        if not isinstance(parsed, (dict, list)):
            raise ConnectorRequestError(
                ProviderError(self.spec.provider_id, "malformed_response", "Reponse JSON inattendue.")
            )
        rows = parsed if isinstance(parsed, list) else (parsed.get("results") or [])
        fetched_at = utcnow_iso()
        companies: list[NormalizedCompany] = []
        for item in rows[: query.clean_limit()]:
            if not isinstance(item, dict):
                continue
            siren = str(item.get("siren") or "").strip()
            formality = item.get("formality") or {}
            content = (formality.get("content") or {}).get("personneMorale") or {}
            ident = (content.get("identite") or {}).get("entreprise") or {}
            name = str(ident.get("denomination") or "").strip()
            if not name:
                continue
            rec = NormalizedCompany(
                provider_id=self.spec.provider_id,
                source_tier=self.spec.category,
                fetched_at=fetched_at,
                legal_name=name,
                country_code="FR",
                jurisdiction="fr",
                registration_number=siren or None,
                identifiers=[CompanyIdentifier("SIREN", siren, siren, "FR", "fr", "INPI-RNE", True)] if siren else [],
                legal_form=ident.get("formeJuridique"),
                activity_status="active" if not formality.get("content", {}).get("natureCessation") else "ceased",
                raw_data_retained=False,
            )
            rec.missing_fields = self._compute_missing_fields(rec)
            rec.provenance = _build_provenance(self.spec, fetched_at, None, {"legal_name": name, "registration_number": siren})
            companies.append(rec)
        return companies


class UsSecEdgarConnector(BaseCompanyConnector):
    """US SEC EDGAR (societes cotees uniquement; User-Agent nominatif requis)."""

    provider_id = "us_sec_edgar"

    def search(self, query: SearchQuery) -> list[NormalizedCompany]:
        ua = str(self.env.get("SEC_EDGAR_USER_AGENT", "")).strip()
        if not ua:
            raise ConnectorRequestError(
                ProviderError(self.spec.provider_id, "unauthorized", "SEC_EDGAR_USER_AGENT absent.")
            )
        if not query.official_id:
            return []
        cik = canonicalize_identifier(query.official_id, "CIK")
        if not (len(cik) == 10 and cik.isdigit()):
            return []
        url = f"{self.spec.base_url}/submissions/CIK{cik}.json"
        payload = self._fetch_json(url, headers={"User-Agent": ua})
        if not payload or not payload.get("name"):
            return []
        fetched_at = utcnow_iso()
        biz = ((payload.get("addresses") or {}).get("business")) or {}
        addr = CompanyAddress(
            street=biz.get("street1"),
            postal_code=biz.get("zipCode"),
            city=biz.get("city"),
            region=biz.get("stateOrCountry"),
            country_code="US",
        )
        source_url = f"https://www.sec.gov/edgar/browse/?CIK={cik}"
        rec = NormalizedCompany(
            provider_id=self.spec.provider_id,
            source_tier=self.spec.category,
            fetched_at=fetched_at,
            legal_name=str(payload["name"]).strip(),
            country_code="US",
            jurisdiction=(payload.get("stateOfIncorporation") or "us").lower(),
            registration_number=cik,
            identifiers=[CompanyIdentifier("CIK", cik, cik, "US", "us", "SEC", True)],
            address=addr,
            activity_status="active",
            source_url=source_url,
            raw_data_retained=True,
            raw_payload=payload,
        )
        rec.missing_fields = self._compute_missing_fields(rec)
        rec.provenance = _build_provenance(self.spec, fetched_at, source_url, {"legal_name": rec.legal_name, "cik": cik})
        return [rec]


class OpenCorporatesConnector(BaseCompanyConnector):
    """OpenCorporates API v0.4 — Licence commerciale obligatoire !

    Un resultat OpenCorporates est TOUJOURS marque commercial_aggregator
    (jamais official_registry ni confirmation officielle).
    """

    provider_id = "opencorporates_v04"

    def search(self, query: SearchQuery) -> list[NormalizedCompany]:
        gate = str(self.env.get("OPENCORPORATES_COMMERCIAL_LICENSE", "")).strip().lower()
        if gate != "true":
            raise ConnectorRequestError(
                ProviderError(
                    self.spec.provider_id,
                    "license_blocked",
                    "Licence commerciale OpenCorporates non confirmee (OPENCORPORATES_COMMERCIAL_LICENSE!=true).",
                )
            )
        token = str(self.env.get("OPENCORPORATES_API_TOKEN", "")).strip()
        if not token:
            raise ConnectorRequestError(
                ProviderError(self.spec.provider_id, "unauthorized", "OPENCORPORATES_API_TOKEN absent.")
            )
        params: dict[str, str] = {"api_token": token}
        if query.official_id and query.country_code:
            jur = query.country_code.lower()
            url = (
                f"{self.spec.base_url}/companies/{urllib.parse.quote(jur)}/"
                f"{urllib.parse.quote(query.official_id.strip())}?{urllib.parse.urlencode(params)}"
            )
            payload = self._fetch_json(url)
            comp = ((payload.get("results") or {}).get("company")) if isinstance(payload.get("results"), dict) else None
            rows = [comp] if comp else []
        elif query.name:
            params["q"] = query.name.strip()
            params["per_page"] = str(min(query.clean_limit(), 30))
            if query.country_code:
                params["jurisdiction_code"] = query.country_code.lower()
            url = f"{self.spec.base_url}/companies/search?{urllib.parse.urlencode(params)}"
            payload = self._fetch_json(url)
            raw_items = ((payload.get("results") or {}).get("companies")) or []
            rows = [x.get("company") for x in raw_items if isinstance(x, dict) and isinstance(x.get("company"), dict)]
        else:
            return []

        fetched_at = utcnow_iso()
        companies: list[NormalizedCompany] = []
        for item in rows:
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            jur = str(item.get("jurisdiction_code") or "").lower()
            cc = normalize_country_code(jur.split("_")[0]) if jur else None
            num = str(item.get("company_number") or "").strip()
            raw_status = str(item.get("current_status") or "").lower()
            activity = "active" if "active" in raw_status else ("ceased" if any(k in raw_status for k in ("dissolv", "inactive", "closed", "struck")) else "unknown")
            prev = [str(p.get("company_name")).strip() for p in (item.get("previous_names") or []) if isinstance(p, dict) and p.get("company_name")]
            reg_addr = item.get("registered_address") or {}
            addr = CompanyAddress(
                street=reg_addr.get("street_address") if isinstance(reg_addr, dict) else None,
                postal_code=reg_addr.get("postal_code") if isinstance(reg_addr, dict) else None,
                city=reg_addr.get("locality") if isinstance(reg_addr, dict) else None,
                country_code=cc,
                formatted=item.get("registered_address_in_full"),
            )
            source_url = item.get("opencorporates_url")
            rec = NormalizedCompany(
                provider_id=self.spec.provider_id,
                source_tier="commercial_aggregator",
                fetched_at=fetched_at,
                legal_name=name,
                former_names=prev,
                country_code=cc,
                jurisdiction=jur or None,
                registration_number=num or None,
                identifiers=[CompanyIdentifier("REGISTER_ID", num, canonicalize_identifier(num), cc, jur, "OPENCORPORATES", False)] if num else [],
                address=addr,
                legal_form=item.get("company_type"),
                activity_status=activity,
                raw_status=item.get("current_status"),
                creation_date=item.get("incorporation_date"),
                closure_date=item.get("dissolution_date"),
                source_url=source_url,
                raw_data_retained=False,
                warnings=["opencorporates_is_commercial_aggregator_not_official_confirmation"],
            )
            rec.missing_fields = self._compute_missing_fields(rec)
            rec.provenance = _build_provenance(
                self.spec, fetched_at, source_url, {"legal_name": name, "registration_number": num}
            )
            companies.append(rec)
        return companies


_CONNECTOR_CLASSES: dict[str, type[BaseCompanyConnector]] = {
    "fr_recherche_entreprises": FranceRechercheEntreprisesConnector,
    "gleif_v1": GleifConnector,
    "no_brreg": NorwayBrregConnector,
    "fi_prh_ytj": FinlandPrhYtjConnector,
    "eu_vies_vat": EuViesVatConnector,
    "gb_companies_house": CompaniesHouseConnector,
    "fr_insee_sirene": FranceInseeSireneConnector,
    "fr_inpi_rne": FranceInpiRneConnector,
    "us_sec_edgar": UsSecEdgarConnector,
    "opencorporates_v04": OpenCorporatesConnector,
}


def build_default_connectors(
    registry: ProviderRegistry | None = None,
    *,
    http_get: HttpGetFn | None = None,
    http_post: HttpPostFn | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = 8.0,
) -> dict[str, BaseCompanyConnector]:
    reg = registry or ProviderRegistry(PROVIDER_REGISTRY)
    connectors: dict[str, BaseCompanyConnector] = {}
    for spec in reg.all():
        cls = _CONNECTOR_CLASSES.get(spec.provider_id)
        if cls is not None:
            connectors[spec.provider_id] = cls(
                spec, http_get=http_get, http_post=http_post, env=env, timeout=timeout
            )
    return connectors
