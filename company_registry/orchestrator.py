"""Orchestrateur central de recherche et verification internationale d'entreprises.

Selectionne les fournisseurs pertinents selon le pays, l'identifiant et les
licences actives, respecte les quotas locaux, isole les pannes individuelles,
fusionne uniquement les resultats prouves compatibles sans effacer la
provenance, et signale les doublons potentiels dans la base BatiSwift.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from .connectors import (
    BaseCompanyConnector,
    ConnectorRequestError,
    build_default_connectors,
)
from .matching import cluster_and_merge, resolve_duplicates
from .models import (
    NormalizedCompany,
    ProviderError,
    ProviderStatus,
    SearchQuery,
    SearchResult,
)
from .normalize import normalize_country_code, validate_identifier_format
from .providers import PROVIDER_REGISTRY, ProviderRegistry


class SimpleRateLimiter:
    """Limiteur glissant par fournisseur (memoire locale, thread-safe)."""

    def __init__(self, window_seconds: float = 60.0):
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str, limit_per_minute: int, now: float | None = None) -> bool:
        ts = now if now is not None else time.monotonic()
        with self._lock:
            q = self._buckets[key]
            while q and ts - q[0] > self.window_seconds:
                q.popleft()
            if len(q) >= max(1, limit_per_minute):
                return False
            q.append(ts)
            return True


class CompanySearchOrchestrator:
    def __init__(
        self,
        *,
        registry: ProviderRegistry | None = None,
        connectors: dict[str, BaseCompanyConnector] | None = None,
        env: Mapping[str, str] | None = None,
        rate_limiter: SimpleRateLimiter | None = None,
        existing_companies_provider: Callable[[SearchQuery], Iterable[dict[str, Any]]] | None = None,
        max_retries_transient: int = 1,
    ):
        self.registry = registry or ProviderRegistry(PROVIDER_REGISTRY)
        self.env = env
        self.connectors = (
            connectors
            if connectors is not None
            else build_default_connectors(self.registry, env=env)
        )
        self.rate_limiter = rate_limiter or SimpleRateLimiter()
        self.existing_companies_provider = existing_companies_provider
        self.max_retries_transient = max(0, min(max_retries_transient, 2))

    def search(self, query: SearchQuery) -> SearchResult:
        cc = normalize_country_code(query.country_code)
        norm_query = SearchQuery(
            name=(query.name or "").strip() or None,
            country_code=cc,
            city=(query.city or "").strip() or None,
            postal_code=(query.postal_code or "").strip() or None,
            official_id=(query.official_id or "").strip() or None,
            id_type=(query.id_type or "").strip().upper() or None,
            vat_number=(query.vat_number or "").strip() or None,
            limit=query.clean_limit(),
            include_aggregators=bool(query.include_aggregators),
        )

        query_summary = {
            "name": norm_query.name,
            "country_code": norm_query.country_code,
            "city": norm_query.city,
            "postal_code": norm_query.postal_code,
            "official_id": norm_query.official_id,
            "id_type": norm_query.id_type,
            "vat_number": norm_query.vat_number,
        }

        if not (norm_query.name or norm_query.official_id or norm_query.vat_number):
            return SearchResult(
                query=query_summary,
                companies=[],
                provider_statuses=[],
                conflicts=[],
                degraded=False,
                all_providers_unavailable=False,
                manual_fallback_recommended=True,
                message="Veuillez renseigner un nom d'entreprise ou un identifiant officiel.",
            )

        if norm_query.official_id and norm_query.id_type:
            valid, _canonical, reason = validate_identifier_format(
                norm_query.id_type, norm_query.official_id, norm_query.country_code
            )
            if not valid:
                return SearchResult(
                    query=query_summary,
                    companies=[],
                    provider_statuses=[
                        ProviderStatus(
                            provider_id="orchestrator",
                            status="error",
                            error=ProviderError(
                                "orchestrator",
                                "invalid_query",
                                f"Format d'identifiant invalide ({reason}).",
                            ),
                        )
                    ],
                    conflicts=[],
                    degraded=False,
                    all_providers_unavailable=False,
                    manual_fallback_recommended=True,
                    message="Le format de l'identifiant officiel saisi semble invalide.",
                )

        selected, skipped = self.registry.select_for_query(
            country_code=norm_query.country_code,
            id_type=norm_query.id_type,
            has_name=bool(norm_query.name),
            has_official_id=bool(norm_query.official_id or norm_query.vat_number),
            include_aggregators=norm_query.include_aggregators,
            env=self.env,
        )

        statuses: list[ProviderStatus] = [
            ProviderStatus(provider_id=spec.provider_id, status="disabled", reason=reason)
            for spec, reason in skipped
        ]
        all_records: list[NormalizedCompany] = []
        attempted = 0
        succeeded = 0
        failed = 0

        for spec in selected:
            connector = self.connectors.get(spec.provider_id)
            if connector is None:
                statuses.append(
                    ProviderStatus(provider_id=spec.provider_id, status="skipped", reason="connector_not_implemented")
                )
                continue

            if not self.rate_limiter.allow(spec.provider_id, spec.rate_limit_per_minute):
                failed += 1
                statuses.append(
                    ProviderStatus(
                        provider_id=spec.provider_id,
                        status="rate_limited",
                        error=ProviderError(
                            spec.provider_id,
                            "rate_limited",
                            "Quota interne depasse pour ce fournisseur.",
                            retryable=True,
                        ),
                    )
                )
                continue

            attempted += 1
            start = time.monotonic()
            last_error: ProviderError | None = None
            records: list[NormalizedCompany] | None = None

            for attempt in range(self.max_retries_transient + 1):
                try:
                    records = connector.search(norm_query)
                    last_error = None
                    break
                except ConnectorRequestError as exc:
                    last_error = exc.error
                    if not exc.error.retryable or attempt >= self.max_retries_transient:
                        break
                except (AttributeError, KeyError, TypeError, ValueError) as exc:
                    last_error = ProviderError(
                        spec.provider_id, "unavailable", f"Erreur interne connecteur: {exc}", retryable=False
                    )
                    break

            latency_ms = int((time.monotonic() - start) * 1000)
            if last_error is not None:
                failed += 1
                statuses.append(
                    ProviderStatus(
                        provider_id=spec.provider_id,
                        status="rate_limited" if last_error.code == "rate_limited" else "error",
                        latency_ms=latency_ms,
                        error=last_error,
                    )
                )
                continue

            succeeded += 1
            rows = records or []
            all_records.extend(rows)
            statuses.append(
                ProviderStatus(
                    provider_id=spec.provider_id,
                    status="ok" if rows else "empty",
                    result_count=len(rows),
                    latency_ms=latency_ms,
                )
            )

        merged_companies, cluster_conflicts = cluster_and_merge(all_records)

        # Detection de doublons contre la base BatiSwift existante
        existing_rows: list[dict[str, Any]] = []
        if self.existing_companies_provider is not None and merged_companies:
            existing_rows = list(self.existing_companies_provider(norm_query) or [])

        for company in merged_companies:
            dup = resolve_duplicates(company, existing_rows)
            company["duplicate_assessment"] = dup.to_dict()

        # Tri : confirmes officiellement en premier, puis doublons/nom
        merged_companies.sort(
            key=lambda c: (
                0 if c.get("official_confirmation") else 1,
                0 if not c.get("conflicts") else 1,
                -len(c.get("sources") or []),
            )
        )
        merged_companies = merged_companies[: norm_query.clean_limit()]

        all_unavailable = attempted > 0 and succeeded == 0 and failed > 0
        degraded = failed > 0 and succeeded > 0
        manual_fallback = all_unavailable or not merged_companies

        if all_unavailable:
            message = (
                "Les fournisseurs externes sont temporairement indisponibles. "
                "Cela ne signifie pas que votre entreprise n'existe pas : vous pouvez continuer en mode manuel."
            )
        elif not merged_companies:
            message = (
                "Aucune entreprise correspondante n'a ete trouvee dans les sources disponibles. "
                "Vous pouvez creer votre compte personnel ou poursuivre la declaration manuellement."
            )
        elif degraded:
            message = (
                f"{len(merged_companies)} resultat(s) trouve(s) en mode degrade "
                "(certaines sources externes etaient indisponibles)."
            )
        else:
            message = f"{len(merged_companies)} resultat(s) trouve(s)."

        return SearchResult(
            query=query_summary,
            companies=merged_companies,
            provider_statuses=statuses,
            conflicts=cluster_conflicts,
            degraded=degraded,
            all_providers_unavailable=all_unavailable,
            manual_fallback_recommended=manual_fallback,
            message=message,
        )
