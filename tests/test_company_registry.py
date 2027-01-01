"""Tests du moteur international de recherche/verification et des droits d'equipe.

Les tests simules (unitaires) utilisent exclusivement des transports HTTP
injectes et sont strictement separes des tests d'appels reels aux API
publiques ouvertes (opt-in via RUN_LIVE_REGISTRY_TESTS=1).
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from company_registry import (
    PROVIDER_REGISTRY,
    CompanyIdentifier,
    CompanyOfficer,
    CompanySearchOrchestrator,
    NormalizedCompany,
    ProviderRegistry,
    SearchQuery,
    SimpleRateLimiter,
    build_default_connectors,
    evaluate_authority,
    match_company_pair,
    normalize_legal_name,
    validate_identifier_format,
)
from company_registry.matching import compute_freshness_status
from team_entitlements import (
    can_subscribe_solo_or_team,
    evaluate_team_seats,
    resolve_combined_rights,
)


def _json_bytes(obj: dict) -> bytes:
    return json.dumps(obj).encode("utf-8")


def _sample_fr_response(name="BOUYGUES BATIMENT", siren="572015246", status="A", cp="78280", city="GUYANCOURT"):
    return _json_bytes({
        "results": [{
            "siren": siren,
            "nom_raison_sociale": name,
            "etat_administratif": status,
            "date_creation": "1957-01-01",
            "date_mise_a_jour_rne": "2026-12-01",
            "siege": {
                "siret": f"{siren}00014",
                "adresse": f"1 AVENUE EUGENE FREYSSINET {cp} {city}",
                "code_postal": cp,
                "libelle_commune": city,
            },
            "dirigeants": [{
                "nom": "MARTIN",
                "prenoms": "JEAN",
                "qualite": "President",
                "type_dirigeant": "personne physique",
            }],
        }]
    })


def _sample_gleif_response(name="Bouygues Batiment", cc="FR", reg_as="572015246", status="ACTIVE", lei="969500ABCD1234567890"):
    return _json_bytes({
        "data": [{
            "id": lei,
            "attributes": {
                "lei": lei,
                "entity": {
                    "legalName": {"name": name},
                    "otherNames": [{"name": "Ancien Nom BTP SAS"}],
                    "legalAddress": {
                        "addressLines": ["1 Avenue Eugene Freyssinet"],
                        "postalCode": "78280",
                        "city": "Guyancourt",
                        "country": cc,
                    },
                    "jurisdiction": cc,
                    "registeredAs": reg_as,
                    "registeredAt": {"id": "RA000192"},
                    "status": status,
                },
                "registration": {"lastUpdateDate": "2026-11-15T10:00:00Z"},
            },
        }]
    })


class CompanyRegistryMockedTests(unittest.TestCase):
    def _make_orchestrator(self, routes: dict[str, tuple[int, dict, bytes]], **kwargs):
        def fake_get(url: str, headers: dict[str, str], timeout: float):
            for needle, response in routes.items():
                if needle in url:
                    if isinstance(response, Exception):
                        raise response
                    return response
            return 200, {}, _json_bytes({"results": [], "data": []})

        env = kwargs.pop("env", {})
        reg = ProviderRegistry(PROVIDER_REGISTRY)
        conns = build_default_connectors(reg, http_get=fake_get, env=env)
        return CompanySearchOrchestrator(registry=reg, connectors=conns, env=env, **kwargs)

    # 1. Recherche par nom
    def test_01_search_by_name(self):
        orch = self._make_orchestrator({
            "recherche-entreprises.api.gouv.fr": (200, {}, _sample_fr_response()),
        })
        res = orch.search(SearchQuery(name="Bouygues Batiment", country_code="FR"))
        self.assertGreaterEqual(len(res.companies), 1)
        self.assertTrue(res.companies[0]["official_confirmation"])
        self.assertTrue(res.not_legal_certification)

    # 2. Recherche par identifiant officiel + validation Luhn
    def test_02_search_by_official_id_and_invalid_id(self):
        ok, norm, err = validate_identifier_format("SIREN", "572 015 246", "FR")
        self.assertTrue(ok, err)
        self.assertEqual(norm, "572015246")
        bad, _, _ = validate_identifier_format("SIREN", "123456789", "FR")
        self.assertFalse(bad)
        orch = self._make_orchestrator({})
        res = orch.search(SearchQuery(official_id="123456789", id_type="SIREN", country_code="FR"))
        self.assertEqual(res.companies, [])
        self.assertEqual(res.provider_statuses[0].error.code, "invalid_query")

    # 3. Routage par pays (Norvege & Finlande sans appeler France)
    def test_03_country_routing_no_and_fi(self):
        called: list[str] = []

        def fake_get(url: str, _h, _t):
            called.append(url)
            if "data.brreg.no" in url:
                return 200, {}, _json_bytes({
                    "_embedded": {"enheter": [{
                        "organisasjonsnummer": "923609016",
                        "navn": "EQUINOR ASA",
                        "forretningsadresse": {"adresse": ["Forusbeen 50"], "postnummer": "4035", "poststed": "STAVANGER"},
                        "konkurs": False,
                    }]}
                })
            return 200, {}, _json_bytes({"data": []})

        reg = ProviderRegistry(PROVIDER_REGISTRY)
        orch = CompanySearchOrchestrator(registry=reg, connectors=build_default_connectors(reg, http_get=fake_get, env={}), env={})
        res = orch.search(SearchQuery(name="Equinor", country_code="NO"))
        self.assertTrue(any("data.brreg.no" in u for u in called))
        self.assertFalse(any("recherche-entreprises.api.gouv.fr" in u for u in called))
        self.assertEqual(res.companies[0]["country_code"], "NO")

    # 4, 5, 6. Accents, abreviations, suffixes juridiques et anciennes denominations
    def test_04_05_06_normalization_accents_abbreviations_suffixes(self):
        self.assertEqual(
            normalize_legal_name("Sté Électricité Générale du Rhône S.A.S."),
            normalize_legal_name("SOCIETE ELECTRICITE GENERALE RHONE"),
        )
        self.assertEqual(
            normalize_legal_name("Nordic Build Oyj"),
            normalize_legal_name("nordic build"),
        )
        self.assertEqual(
            normalize_legal_name("Müller & Söhne GmbH"),
            normalize_legal_name("muller and sohne"),
        )

    # 7. Multi-fournisseurs (officiel + GLEIF fusionnes sans perdre la provenance)
    def test_07_multi_provider_merge_preserves_provenance(self):
        orch = self._make_orchestrator({
            "recherche-entreprises.api.gouv.fr": (200, {}, _sample_fr_response()),
            "api.gleif.org": (200, {}, _sample_gleif_response()),
        })
        res = orch.search(SearchQuery(name="Bouygues Batiment", country_code="FR"))
        self.assertEqual(len(res.companies), 1)
        providers = {s["provider_id"] for s in res.companies[0]["sources"]}
        self.assertEqual(providers, {"fr_recherche_entreprises", "gleif_v1"})
        self.assertTrue(res.companies[0]["official_confirmation"])

    # 8. Resultats contradictoires (statut actif vs inactif)
    def test_08_conflicting_sources_flagged(self):
        orch = self._make_orchestrator({
            "recherche-entreprises.api.gouv.fr": (200, {}, _sample_fr_response(status="A")),
            "api.gleif.org": (200, {}, _sample_gleif_response(status="INACTIVE")),
        })
        res = orch.search(SearchQuery(name="Bouygues Batiment", country_code="FR"))
        self.assertEqual(res.companies[0]["confidence_level"], "official_with_conflicts")
        fields = {c["field"] for c in res.companies[0]["conflicts"]}
        self.assertIn("activity_status", fields)

    # 9. Detection de doublons dans la base BatiSwift
    def test_09_duplicate_detection(self):
        existing = [{
            "id": 42,
            "legal_name": "Ancienne Raison Sociale SAS",
            "former_names": ["BOUYGUES BATIMENT"],
            "country_code": "FR",
            "identifiers": [{"id_type": "SIREN", "value": "572015246", "normalized_value": "572015246", "country_code": "FR"}],
        }]
        orch = self._make_orchestrator(
            {"recherche-entreprises.api.gouv.fr": (200, {}, _sample_fr_response())},
            existing_companies_provider=lambda _q: existing,
        )
        res = orch.search(SearchQuery(name="Bouygues", country_code="FR"))
        dup = res.companies[0]["duplicate_assessment"]
        self.assertTrue(dup["block_auto_create"])
        self.assertEqual(dup["matched_company_id"], 42)
        self.assertIn(dup["status"], ("known_company", "potential_alias"))

    # 10. Homonymes : meme nom mais identifiants differents -> jamais fusionnes !
    def test_10_homonyms_never_merged(self):
        a = NormalizedCompany(
            provider_id="fr_recherche_entreprises", source_tier="official_aggregator", fetched_at="",
            legal_name="Martin Plomberie SAS", country_code="FR",
            identifiers=[CompanyIdentifier("SIREN", "111111111", "111111111", "FR")],
        )
        b = NormalizedCompany(
            provider_id="fr_recherche_entreprises", source_tier="official_aggregator", fetched_at="",
            legal_name="Martin Plomberie SAS", country_code="FR",
            identifiers=[CompanyIdentifier("SIREN", "222222222", "222222222", "FR")],
        )
        dec = match_company_pair(a, b)
        self.assertFalse(dec.same_entity)
        self.assertFalse(dec.auto_merge_allowed)
        self.assertIn("conflicting_official_identifier_homonym", dec.reasons)

    # 11 & 12. Correspondance exacte vs ambigue (nom seul jamais auto-fusionne)
    def test_11_12_exact_vs_ambiguous_name_only(self):
        a = NormalizedCompany(provider_id="p1", source_tier="open_aggregator", fetched_at="", legal_name="Alpha BTP", country_code="FR")
        b = NormalizedCompany(provider_id="p2", source_tier="open_aggregator", fetched_at="", legal_name="Alpha BTP", country_code="FR")
        dec = match_company_pair(a, b)
        self.assertEqual(dec.level, "ambiguous")
        self.assertFalse(dec.auto_merge_allowed)
        self.assertTrue(dec.requires_human_review)

    # 13. Fournisseur indisponible ne signifie pas absence d'entreprise
    def test_13_all_providers_unavailable(self):
        orch = self._make_orchestrator({
            "recherche-entreprises.api.gouv.fr": ConnectionError("network down"),
            "api.gleif.org": (503, {}, b""),
        }, max_retries_transient=0)
        res = orch.search(SearchQuery(name="Test BTP", country_code="FR"))
        self.assertTrue(res.all_providers_unavailable)
        self.assertTrue(res.manual_fallback_recommended)
        self.assertIn("ne signifie pas", res.message)

    # 14. Quota depasse (interne + HTTP 429)
    def test_14_rate_limit_exceeded(self):
        limiter = SimpleRateLimiter()
        self.assertTrue(limiter.allow("p", 1, now=1.0))
        self.assertFalse(limiter.allow("p", 1, now=2.0))
        orch = self._make_orchestrator({
            "recherche-entreprises.api.gouv.fr": (429, {}, b""),
        }, max_retries_transient=0)
        res = orch.search(SearchQuery(name="Test", country_code="FR"))
        fr_status = next(s for s in res.provider_statuses if s.provider_id == "fr_recherche_entreprises")
        self.assertEqual(fr_status.status, "rate_limited")

    # 15. API non authentifiee / licence OpenCorporates bloquee par defaut
    def test_15_unauthorized_and_opencorporates_license_gate(self):
        reg = ProviderRegistry(PROVIDER_REGISTRY)
        enabled, reason = reg.is_enabled("opencorporates_v04", env={})
        self.assertFalse(enabled)
        self.assertIn("commercial_license_not_confirmed", reason)
        enabled2, reason2 = reg.is_enabled("gb_companies_house", env={})
        self.assertFalse(enabled2)
        self.assertIn("COMPANIES_HOUSE_API_KEY", reason2)

    # 16. Reponse JSON malformee
    def test_16_malformed_json_response(self):
        orch = self._make_orchestrator({
            "recherche-entreprises.api.gouv.fr": (200, {}, b"{invalid json"),
            "api.gleif.org": (200, {}, _sample_gleif_response()),
        }, max_retries_transient=0)
        res = orch.search(SearchQuery(name="Bouygues", country_code="FR"))
        self.assertTrue(res.degraded)
        # GLEIF seul ne doit JAMAIS etre marque official_confirmation=True !
        self.assertFalse(res.companies[0]["official_confirmation"])
        self.assertEqual(res.companies[0]["confidence_level"], "aggregator_only_unconfirmed")

    # 17. Source officielle indisponible, repli vers OpenCorporates (si licence activee)
    def test_17_opencorporates_never_official_confirmation(self):
        oc_body = _json_bytes({
            "results": {"companies": [{"company": {
                "name": "Example Corp Ltd",
                "jurisdiction_code": "gb",
                "company_number": "01234567",
                "current_status": "Active",
                "opencorporates_url": "https://opencorporates.com/companies/gb/01234567",
            }}]}
        })
        orch = self._make_orchestrator(
            {
                "api.opencorporates.com": (200, {}, oc_body),
                "api.company-information.service.gov.uk": (503, {}, b""),
                "api.gleif.org": (200, {}, _json_bytes({"data": []})),
            },
            env={
                "COMPANIES_HOUSE_API_KEY": "fake-test-key",
                "OPENCORPORATES_COMMERCIAL_LICENSE": "true",
                "OPENCORPORATES_API_TOKEN": "fake-oc-token",
            },
            max_retries_transient=0,
        )
        res = orch.search(SearchQuery(name="Example Corp", country_code="GB"))
        self.assertEqual(len(res.companies), 1)
        self.assertFalse(res.companies[0]["official_confirmation"])
        self.assertEqual(res.companies[0]["confidence_level"], "aggregator_only_unconfirmed")

    # 18. Fraicheur des donnees anciennes
    def test_18_stale_data_detection(self):
        old = (datetime.now(UTC) - timedelta(days=365)).isoformat()
        recent = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        self.assertEqual(compute_freshness_status(old), "stale")
        self.assertEqual(compute_freshness_status(recent), "fresh")

    # 19 & 20. Donnees insuffisantes et verification manuelle / autorite
    def test_19_20_insufficient_data_and_authority_never_auto_admin(self):
        orch = self._make_orchestrator({})
        empty = orch.search(SearchQuery())
        self.assertTrue(empty.manual_fallback_recommended)

        officers = [
            CompanyOfficer(full_name="Jean Martin", role="President", is_current=True),
            CompanyOfficer(full_name="Claire Dupont", role="Fondatrice", is_current=False, resigned_at="2022-05-01"),
        ]
        auth_rep = evaluate_authority("Jean Martin", officers, requested_role="workspace_admin")
        self.assertEqual(auth_rep.authority_role_candidate, "current_legal_representative")
        self.assertFalse(auth_rep.auto_grant_admin)
        self.assertTrue(auth_rep.manual_review_required)

        auth_hist = evaluate_authority("Claire Dupont", officers, requested_role="workspace_admin")
        self.assertEqual(auth_hist.authority_role_candidate, "historical_founder")
        self.assertFalse(auth_hist.auto_grant_admin)

    # Droits Solo + Equipe, sieges et non-desactivation arbitraire
    def test_team_and_solo_entitlements(self):
        future = (datetime.now(UTC) + timedelta(days=30)).isoformat()
        combined = resolve_combined_rights(
            {"pro_active": False, "laz_active": True, "plan": "laz_solo", "current_period_end": future},
            [{"team_id": 7, "team_name": "Equipe Alpha", "plan_code": "pro_equipe", "status": "active", "membership_status": "active", "role": "member", "current_period_end": future}],
        )
        self.assertTrue(combined["pro_active"])
        self.assertTrue(combined["laz_active"])
        self.assertTrue(combined["personal_laz_active"])
        self.assertTrue(combined["team_pro_active"])
        self.assertEqual(len(combined["sources"]), 2)
        self.assertEqual(combined["contract_version"], "2.0")

        ok_solo, note = can_subscribe_solo_or_team(None, "laz_solo", is_active_team_member=True)
        self.assertTrue(ok_solo)
        self.assertEqual(note, "member_personal_solo_allowed_alongside_team")

        seats = evaluate_team_seats(seat_limit=3, active_members=4, pending_invitations=1, pending_duplicate_emails=1)
        self.assertTrue(seats.over_capacity)
        self.assertFalse(seats.can_invite)
        self.assertTrue(seats.requires_controlled_reduction)


@unittest.skipUnless(os.environ.get("RUN_LIVE_REGISTRY_TESTS") == "1", "Live tests opt-in only")
class CompanyRegistryLivePublicTests(unittest.TestCase):
    def test_live_public_fr_and_gleif_and_nordics(self):
        reg = ProviderRegistry(PROVIDER_REGISTRY)
        orch = CompanySearchOrchestrator(registry=reg, env={})

        fr = orch.search(SearchQuery(name="Bouygues", country_code="FR", limit=3))
        self.assertTrue(any(s.status == "ok" for s in fr.provider_statuses), fr.provider_statuses)
        self.assertGreaterEqual(len(fr.companies), 1)

        no = orch.search(SearchQuery(name="Equinor", country_code="NO", limit=2))
        self.assertTrue(any(s.provider_id == "no_brreg" and s.status == "ok" for s in no.provider_statuses))

        fi = orch.search(SearchQuery(name="Nokia", country_code="FI", limit=2))
        self.assertTrue(any(s.provider_id == "fi_prh_ytj" and s.status == "ok" for s in fi.provider_statuses))


if __name__ == "__main__":
    unittest.main(verbosity=2)
