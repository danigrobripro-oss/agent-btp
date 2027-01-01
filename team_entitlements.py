"""Resolution pure des droits personnels + collectifs (Solo & Equipe).

Preserves la matrice commerciale existante de agent-btp :
- pro_independant (Pro Solo) : Pro Solo + Laz Solo inclus (1 utilisateur)
- pro_equipe      (Pro Equipe) : Pro Equipe + Laz Equipe inclus (10 utilisateurs)
- laz_solo        (Laz Solo) : Laz Solo uniquement (1 utilisateur)
- laz_equipe      (Laz Equipe) : Laz Equipe uniquement (max_users configurable)

Garanties :
- Un membre invite conserve son compte personnel, son abonnement Solo et ses donnees.
- Chaque source de droit est explicitement identifiee (personnel vs equipe).
- Aucune double facturation injustifiee lors d'une invitation ou souscription.
- Une reduction de capacite ne desactive JAMAIS arbitrairement des membres actifs.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

TEAM_PLAN_CODES = frozenset({"laz_equipe", "pro_equipe"})
SOLO_PLAN_CODES = frozenset({"laz_solo", "pro_independant"})
PRO_PLAN_CODES = frozenset({"pro_independant", "pro_equipe"})
LAZ_PLAN_CODES = frozenset({"laz_solo", "laz_equipe", "pro_independant", "pro_equipe"})


@dataclass
class EntitlementSource:
    source_type: str  # personal | team
    plan_code: str
    grants_pro: bool
    grants_laz: bool
    team_id: int | str | None = None
    team_name: str | None = None
    role: str | None = None
    current_period_end: str | None = None
    status: str = "active"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SeatEvaluation:
    seat_limit: int
    active_members: int  # proprietaire inclus si compte dans les membres actifs
    pending_invitations: int
    occupied_seats: int
    available_seats: int
    can_invite: bool
    over_capacity: bool
    over_capacity_count: int
    requires_controlled_reduction: bool
    warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    try:
        dt = datetime.fromisoformat(str(value))
        return dt.replace(tzinfo=None) if dt.tzinfo else dt
    except ValueError:
        return None


def resolve_combined_rights(
    personal_rights: Mapping[str, Any] | None,
    team_grants: Iterable[Mapping[str, Any]] = (),
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Fusionne sans perte les droits personnels et collectifs d'un utilisateur."""
    ref_now = now or _utcnow()
    p = dict(personal_rights or {})
    sources: list[dict[str, Any]] = []

    personal_pro = bool(p.get("pro_active"))
    personal_laz = bool(p.get("laz_active"))
    personal_plan = p.get("plan")
    personal_end = p.get("current_period_end")

    if (personal_pro or personal_laz) and personal_plan:
        sources.append(
            EntitlementSource(
                source_type="personal",
                plan_code=str(personal_plan),
                grants_pro=personal_pro,
                grants_laz=personal_laz,
                current_period_end=str(personal_end) if personal_end else None,
            ).to_dict()
        )

    team_pro = False
    team_laz = False
    active_teams: list[dict[str, Any]] = []

    for grant in team_grants or ():
        if str(grant.get("status") or "").lower() != "active":
            continue
        if str(grant.get("membership_status") or "active").lower() != "active":
            continue
        period_end = _parse_dt(grant.get("current_period_end"))
        if period_end is not None and period_end <= ref_now:
            continue
        plan_code = str(grant.get("plan_code") or "")
        if plan_code not in TEAM_PLAN_CODES:
            continue
        grants_pro = plan_code in PRO_PLAN_CODES
        grants_laz = plan_code in LAZ_PLAN_CODES
        team_pro = team_pro or grants_pro
        team_laz = team_laz or grants_laz
        src = EntitlementSource(
            source_type="team",
            plan_code=plan_code,
            grants_pro=grants_pro,
            grants_laz=grants_laz,
            team_id=grant.get("team_id"),
            team_name=grant.get("team_name"),
            role=grant.get("role") or "member",
            current_period_end=period_end.isoformat() if period_end else None,
        ).to_dict()
        sources.append(src)
        active_teams.append(src)

    combined_pro = personal_pro or team_pro
    combined_laz = personal_laz or team_laz

    # Double couverture detectee (Solo actif + Equipe active) -> alerte informationnelle
    # sans JAMAIS resilier automatiquement l'abonnement personnel !
    double_coverage_warnings: list[str] = []
    if personal_pro and team_pro:
        double_coverage_warnings.append("personal_pro_overlaps_team_pro_keep_personal_active")
    elif personal_laz and team_laz and not personal_pro:
        double_coverage_warnings.append("personal_laz_overlaps_team_laz_keep_personal_active")

    # Conserve tous les champs v1 inchanges pour compatibilite ascendante avec Laz/BatiAdmin.
    effective_plan = personal_plan
    if not effective_plan and active_teams:
        # Priorite au droit le plus large parmi les equipes actives
        pro_team = next((t for t in active_teams if t["grants_pro"]), None)
        effective_plan = (pro_team or active_teams[0])["plan_code"]

    return {
        "contract_version": "2.0",
        "pro_active": combined_pro,
        "laz_active": combined_laz,
        "personal_pro_active": personal_pro,
        "personal_laz_active": personal_laz,
        "team_pro_active": team_pro,
        "team_laz_active": team_laz,
        "plan": effective_plan,
        "personal_plan": personal_plan,
        "max_users": p.get("max_users"),
        "current_period_end": p.get("current_period_end"),
        "cancel_at_period_end": bool(p.get("cancel_at_period_end", False)),
        "laz_deferred_until": p.get("laz_deferred_until"),
        "ai_modules": list(p.get("ai_modules") or []),
        "sources": sources,
        "active_teams": active_teams,
        "double_coverage_warnings": double_coverage_warnings,
    }


def evaluate_team_seats(
    *,
    seat_limit: int,
    active_members: int,
    pending_invitations: int,
    pending_duplicate_emails: int = 0,
) -> SeatEvaluation:
    """Evalue les sieges de maniere non contournable et sans desactivation arbitraire.

    ``pending_duplicate_emails`` permet d'eviter le double comptage d'une
    invitation en attente visant deja un membre actif.
    """
    limit = max(0, int(seat_limit or 0))
    active = max(0, int(active_members or 0))
    effective_pending = max(0, int(pending_invitations or 0) - max(0, int(pending_duplicate_emails or 0)))
    occupied = active + effective_pending
    available = max(0, limit - occupied)
    over = occupied > limit
    over_count = max(0, occupied - limit)
    warning = None
    if over:
        warning = (
            "Capacite reduite sous le nombre actuel de membres/invitations : "
            "aucun membre n'est desactive automatiquement. "
            "Revoquez des invitations ou choisissez explicitement les retraits."
        )
    return SeatEvaluation(
        seat_limit=limit,
        active_members=active,
        pending_invitations=effective_pending,
        occupied_seats=occupied,
        available_seats=available,
        can_invite=(not over) and available > 0,
        over_capacity=over,
        over_capacity_count=over_count,
        requires_controlled_reduction=over,
        warning=warning,
    )


def can_subscribe_solo_or_team(
    existing_personal_plan: str | None,
    target_plan: str,
    *,
    is_active_team_member: bool = False,
) -> tuple[bool, str | None]:
    """Empeche les doubles facturations injustifiees tout en preservant l'independance.

    - Un invite peut TOUJOURS souscrire un abonnement Solo personnel.
    - N'importe quel utilisateur (avec ou sans entreprise) peut souscrire Equipe.
    - On bloque uniquement la souscription redondante au meme niveau personnel actif.
    """
    target = (target_plan or "").strip().lower()
    current = (existing_personal_plan or "").strip().lower()
    if target not in (SOLO_PLAN_CODES | TEAM_PLAN_CODES):
        return False, "unknown_plan"
    if current == target:
        return False, "already_subscribed_to_same_plan"
    if current == "pro_equipe" and target in {"pro_independant", "laz_solo", "laz_equipe"}:
        return False, "already_covered_by_higher_personal_plan"
    if current == "pro_independant" and target == "laz_solo":
        return False, "laz_already_included_in_pro_solo"
    if is_active_team_member and target in SOLO_PLAN_CODES:
        # Autorise explicitement : autonomie du membre invite !
        return True, "member_personal_solo_allowed_alongside_team"
    return True, None
