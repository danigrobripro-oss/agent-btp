"""Routes Flask du moteur international, espaces de travail, equipes et audit.

Enregistrement non intrusif via register_company_ecosystem_routes(app, ...).
Toutes les verifications d'autorisation et de sieges se font cote serveur.
Aucun secret ni jeton n'est ecrit dans EcosystemAuditEvent.
"""

from __future__ import annotations

import json
import os
import secrets
from datetime import UTC, datetime, timedelta
from html import escape
from urllib.parse import quote

from flask import jsonify, request

from company_registry import (
    PROVIDER_REGISTRY,
    CompanySearchOrchestrator,
    ProviderRegistry,
    SearchQuery,
    canonicalize_identifier,
    evaluate_authority,
    normalize_country_code,
    normalize_legal_name,
    resolve_duplicates,
)
from database import Artisan, db
from ecosystem_models import (
    CompanyEntity,
    CompanyIdentifier,
    CompanyMembership,
    CompanyMergeAudit,
    EcosystemAuditEvent,
    SubscriptionTeam,
    TeamInvitation,
    TeamMembership,
    Workspace,
    generate_invitation_token,
    hash_invitation_token,
)
from entitlements import get_effective_rights
from team_entitlements import (
    TEAM_PLAN_CODES,
    evaluate_team_seats,
    resolve_combined_rights,
)

_SENSITIVE_DETAIL_KEYS = frozenset({
    "password", "token", "secret", "api_key", "authorization", "raw_token",
})


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _sanitize_details(details: dict | None) -> dict:
    clean: dict = {}
    for k, v in (details or {}).items():
        if any(s in str(k).lower() for s in _SENSITIVE_DETAIL_KEYS):
            continue
        clean[str(k)] = v
    return clean


def log_audit_event(
    action: str,
    *,
    actor_artisan_id: int | None = None,
    actor_type: str = "user",
    target_type: str | None = None,
    target_id: str | int | None = None,
    context_workspace_id: int | None = None,
    details: dict | None = None,
) -> EcosystemAuditEvent:
    ev = EcosystemAuditEvent(
        actor_artisan_id=actor_artisan_id,
        actor_type=actor_type,
        action=action,
        target_type=target_type,
        target_id=str(target_id) if target_id is not None else None,
        context_workspace_id=context_workspace_id,
        details_json=json.dumps(_sanitize_details(details), ensure_ascii=False, default=str),
    )
    db.session.add(ev)
    return ev


def _load_existing_companies(query: SearchQuery) -> list[dict]:
    q = CompanyEntity.query.filter(CompanyEntity.merged_into_id.is_(None))
    if query.country_code:
        q = q.filter(
            (CompanyEntity.country_code == query.country_code)
            | (CompanyEntity.country_code.is_(None))
        )
    rows = q.limit(200).all()
    if not rows:
        return []
    ids_by_company: dict[int, list[dict]] = {}
    for ident in CompanyIdentifier.query.filter(
        CompanyIdentifier.company_id.in_([r.id for r in rows])
    ).all():
        ids_by_company.setdefault(ident.company_id, []).append({
            "id_type": ident.id_type,
            "value": ident.raw_value,
            "normalized_value": ident.normalized_value,
            "country_code": ident.country_code,
            "verified_official": ident.verified_official,
        })
    out: list[dict] = []
    for r in rows:
        try:
            former = json.loads(r.former_names_json or "[]")
        except ValueError:
            former = []
        out.append({
            "id": r.id,
            "legal_name": r.legal_name,
            "trade_name": r.trade_name,
            "former_names": former,
            "country_code": r.country_code,
            "jurisdiction": r.jurisdiction,
            "activity_status": r.activity_status,
            "identifiers": ids_by_company.get(r.id, []),
        })
    return out


def _require_admin_secret():
    expected = os.environ.get("ADMIN_SECRET", "").strip()
    if not expected:
        return jsonify({"error": "ADMIN_SECRET non configure."}), 503
    provided = request.headers.get("X-Admin-Secret", "")
    if not provided or not secrets.compare_digest(provided, expected):
        return jsonify({"error": "Acces administrateur refuse."}), 401
    return None


def _team_grants_for_artisan(artisan_id: int) -> list[dict]:
    memberships = TeamMembership.query.filter_by(artisan_id=artisan_id, status="active").all()
    if not memberships:
        return []
    team_ids = [m.team_id for m in memberships]
    teams = {
        t.id: t
        for t in SubscriptionTeam.query.filter(SubscriptionTeam.id.in_(team_ids)).all()
    }
    grants: list[dict] = []
    for m in memberships:
        team = teams.get(m.team_id)
        if not team:
            continue
        grants.append({
            "team_id": team.id,
            "team_name": team.name,
            "plan_code": team.plan_code,
            "status": team.status,
            "membership_status": m.status,
            "role": m.role,
            "current_period_end": team.current_period_end,
        })
    return grants


def get_combined_rights_for_artisan(artisan_id: int) -> dict:
    """Point d'entree central pour BatiSwift, Pro, Laz et BatiAdmin."""
    personal = get_effective_rights(artisan_id)
    team_grants = _team_grants_for_artisan(artisan_id)
    return resolve_combined_rights(personal, team_grants)


def _compute_team_seat_status(team: SubscriptionTeam) -> dict:
    active_members = TeamMembership.query.filter_by(team_id=team.id, status="active").all()
    active_artisan_ids = [m.artisan_id for m in active_members]
    active_emails = set()
    if active_artisan_ids:
        for (email,) in db.session.query(Artisan.email).filter(Artisan.id.in_(active_artisan_ids)).all():
            if email:
                active_emails.add(email.strip().lower())
    now = _utcnow()
    pending = TeamInvitation.query.filter(
        TeamInvitation.team_id == team.id,
        TeamInvitation.status == "pending",
        TeamInvitation.expires_at > now,
    ).all()
    duplicate_pending = sum(1 for inv in pending if inv.email.strip().lower() in active_emails)
    return evaluate_team_seats(
        seat_limit=team.seat_limit,
        active_members=len(active_members),
        pending_invitations=len(pending),
        pending_duplicate_emails=duplicate_pending,
    ).to_dict()


def _team_is_active(team: SubscriptionTeam) -> bool:
    return (
        team.status == "active"
        and team.plan_code in TEAM_PLAN_CODES
        and isinstance(team.seat_limit, int)
        and team.seat_limit > 0
        and (team.current_period_end is None or team.current_period_end > _utcnow())
    )


def sync_subscription_team_for_artisan(
    artisan_id: int,
    stripe_subscription_id: str | None,
    plan_code: str | None,
    status: str,
    period_end: datetime | None,
) -> SubscriptionTeam | None:
    """Keep persisted team access aligned with the central subscription right."""
    if not stripe_subscription_id:
        return None

    team = (
        SubscriptionTeam.query.filter_by(
            stripe_subscription_id=stripe_subscription_id
        )
        .with_for_update()
        .first()
    )
    rights = get_effective_rights(artisan_id)
    active = (
        status == "active"
        and plan_code in TEAM_PLAN_CODES
        and rights.get("laz_active") is True
        and rights.get("plan") == plan_code
    )

    if not active:
        if team is not None:
            team.status = "inactive"
            team.current_period_end = period_end
        return team

    seat_limit = rights.get("max_users")
    if isinstance(seat_limit, bool) or not isinstance(seat_limit, int) or seat_limit <= 0:
        raise ValueError(
            f"Active team subscription {stripe_subscription_id} has no valid central max_users."
        )

    if team is None:
        artisan = db.session.get(Artisan, artisan_id)
        if artisan is None:
            raise ValueError(f"Subscription owner {artisan_id} does not exist.")
        name = (artisan.nom or "").strip() or f"Equipe {artisan_id}"
        team = SubscriptionTeam(
            name=f"{name} - equipe"[:160],
            owner_artisan_id=artisan_id,
            plan_code=plan_code,
            status="active",
            seat_limit=seat_limit,
            stripe_subscription_id=stripe_subscription_id,
            current_period_end=period_end,
        )
        db.session.add(team)
        db.session.flush()
    else:
        if team.owner_artisan_id != artisan_id:
            raise ValueError(
                f"Subscription {stripe_subscription_id} is linked to a different owner."
            )
        team.plan_code = plan_code
        team.status = "active"
        team.seat_limit = seat_limit
        team.current_period_end = period_end

    owner_membership = TeamMembership.query.filter_by(
        team_id=team.id,
        artisan_id=artisan_id,
    ).first()
    if owner_membership is None:
        db.session.add(
            TeamMembership(
                team_id=team.id,
                artisan_id=artisan_id,
                role="owner",
                status="active",
            )
        )

    return team


def register_company_ecosystem_routes(
    app,
    require_artisan,
    user_rate_limit=None,
    invitation_email_sender=None,
    frontend_url=None,
):
    user_rate_limit = user_rate_limit or (lambda _limit: lambda view: view)
    registry = ProviderRegistry(PROVIDER_REGISTRY)
    orchestrator = CompanySearchOrchestrator(
        registry=registry,
        existing_companies_provider=_load_existing_companies,
    )

    # ---------- Fournisseurs & Recherche ----------
    @app.get("/api/companies/providers")
    @user_rate_limit("60 per hour")
    def list_company_providers():
        return jsonify({"providers": registry.public_catalog()})

    @app.post("/api/companies/search")
    @user_rate_limit("30 per hour")
    def search_companies():
        body = request.get_json(silent=True) or {}
        query = SearchQuery(
            name=body.get("name") or body.get("q"),
            country_code=body.get("country_code") or body.get("country"),
            city=body.get("city"),
            postal_code=body.get("postal_code"),
            official_id=body.get("official_id") or body.get("registration_number"),
            id_type=body.get("id_type") or body.get("registration_type"),
            vat_number=body.get("vat_number"),
            limit=body.get("limit", 10),
            include_aggregators=bool(body.get("include_aggregators", True)),
        )
        result = orchestrator.search(query)
        log_audit_event(
            "company_search",
            actor_type="user",
            details={
                "country_code": result.query.get("country_code"),
                "has_name": bool(result.query.get("name")),
                "has_official_id": bool(result.query.get("official_id")),
                "result_count": len(result.companies),
                "degraded": result.degraded,
            },
        )
        db.session.commit()
        return jsonify(result.to_dict()), 200

    @app.post("/api/companies/verify")
    @user_rate_limit("20 per hour")
    def verify_company():
        body = request.get_json(silent=True) or {}
        official_id = str(body.get("official_id") or "").strip()
        country = normalize_country_code(body.get("country_code") or body.get("country"))
        if not official_id:
            return jsonify({"error": "official_id requis."}), 400
        result = orchestrator.search(
            SearchQuery(
                official_id=official_id,
                id_type=body.get("id_type"),
                country_code=country,
                name=body.get("name"),
                limit=5,
            )
        )
        authority = None
        applicant_name = str(body.get("applicant_name") or "").strip()
        if applicant_name and result.companies:
            officers = result.companies[0].get("officers") or []
            authority = evaluate_authority(
                applicant_name,
                officers,
                requested_role=str(body.get("requested_role") or "applicant"),
            ).to_dict()
        return jsonify({
            "search": result.to_dict(),
            "authority_assessment": authority,
            "not_legal_certification": True,
        }), 200

    @app.post("/api/companies/register-or-claim")
    @require_artisan
    @user_rate_limit("15 per hour")
    def register_or_claim_company():
        body = request.get_json(silent=True) or {}
        legal_name = str(body.get("legal_name") or "").strip()
        country_code = normalize_country_code(body.get("country_code") or body.get("country"))
        if not legal_name:
            return jsonify({"error": "legal_name requis."}), 400

        identifiers = body.get("identifiers") or []
        candidate = {
            "legal_name": legal_name,
            "trade_name": body.get("trade_name"),
            "former_names": body.get("former_names") or [],
            "country_code": country_code,
            "identifiers": identifiers,
        }
        dup = resolve_duplicates(candidate, _load_existing_companies(SearchQuery(country_code=country_code)))
        artisan = db.session.get(Artisan, request.artisan_id)

        if dup.block_auto_create and dup.matched_company_id is not None:
            company = db.session.get(CompanyEntity, int(dup.matched_company_id))
            if company is None:
                return jsonify({"error": "Entreprise existante introuvable."}), 404
            existing_membership = CompanyMembership.query.filter_by(
                company_id=company.id, artisan_id=request.artisan_id
            ).first()
            if existing_membership is None:
                membership = CompanyMembership(
                    company_id=company.id,
                    artisan_id=request.artisan_id,
                    authority_role="applicant",
                    verification_status="pending_review",
                    verification_notes="Demande de rattachement — verification d'autorite requise.",
                )
                db.session.add(membership)
            log_audit_event(
                "company_join_requested",
                actor_artisan_id=request.artisan_id,
                target_type="company",
                target_id=company.id,
                details={"duplicate_status": dup.status, "match_level": dup.match_level},
            )
            db.session.commit()
            return jsonify({
                "action": "claim_requested",
                "company_id": company.id,
                "duplicate_assessment": dup.to_dict(),
                "authority_verification_status": "pending_review",
                "auto_grant_admin": False,
            }), 200

        company = CompanyEntity(
            legal_name=legal_name,
            normalized_name=normalize_legal_name(legal_name, strip_suffix=True) or legal_name.lower(),
            trade_name=body.get("trade_name"),
            former_names_json=json.dumps(body.get("former_names") or [], ensure_ascii=False),
            country_code=country_code,
            jurisdiction=(body.get("jurisdiction") or (country_code.lower() if country_code else None)),
            legal_form=body.get("legal_form"),
            activity_status=body.get("activity_status") or "unknown",
            creation_date=body.get("creation_date"),
            address_street=(body.get("address") or {}).get("street") if isinstance(body.get("address"), dict) else None,
            address_postal_code=(body.get("address") or {}).get("postal_code") if isinstance(body.get("address"), dict) else None,
            address_city=(body.get("address") or {}).get("city") if isinstance(body.get("address"), dict) else None,
            address_formatted=(body.get("address") or {}).get("formatted") if isinstance(body.get("address"), dict) else None,
            verification_status="manual_review_required",
        )
        db.session.add(company)
        db.session.flush()

        for ident in identifiers:
            if not isinstance(ident, dict) or not ident.get("value"):
                continue
            id_type = str(ident.get("id_type") or "REGISTER_ID").upper()
            norm = canonicalize_identifier(ident.get("value"), id_type)
            icc = normalize_country_code(ident.get("country_code")) or country_code or ""
            if not norm:
                continue
            db.session.add(
                CompanyIdentifier(
                    company_id=company.id,
                    country_code=icc,
                    jurisdiction=icc.lower() or None,
                    id_type=id_type,
                    raw_value=str(ident["value"]).strip(),
                    normalized_value=norm,
                    verified_official=False,
                )
            )

        authority = evaluate_authority(
            artisan.nom if artisan else None,
            [],
            requested_role="applicant",
        )
        db.session.add(
            CompanyMembership(
                company_id=company.id,
                artisan_id=request.artisan_id,
                authority_role=authority.authority_role_candidate,
                verification_status=authority.verification_status,
                verification_notes="Creation initiale — controle juridique distinct de l'espace de travail.",
            )
        )
        log_audit_event(
            "company_created",
            actor_artisan_id=request.artisan_id,
            target_type="company",
            target_id=company.id,
            details={"country_code": country_code, "verification_status": company.verification_status},
        )
        db.session.commit()
        return jsonify({
            "action": "company_created",
            "company_id": company.id,
            "verification_status": company.verification_status,
            "authority_assessment": authority.to_dict(),
            "auto_grant_admin": False,
        }), 201

    # ---------- Espaces de travail (aucune entreprise requise) ----------
    @app.get("/api/workspaces/me")
    @require_artisan
    def list_my_workspaces():
        rows = Workspace.query.filter_by(owner_artisan_id=request.artisan_id, is_active=True).all()
        return jsonify({
            "workspaces": [
                {
                    "id": w.id,
                    "name": w.name,
                    "workspace_type": w.workspace_type,
                    "company_id": w.company_id,
                    "created_at": w.created_at.isoformat(),
                }
                for w in rows
            ]
        })

    @app.post("/api/workspaces")
    @require_artisan
    def create_workspace():
        body = request.get_json(silent=True) or {}
        name = str(body.get("name") or "").strip()
        if not name:
            return jsonify({"error": "Nom de l'espace requis."}), 400
        company_id = body.get("company_id")
        if company_id is not None:
            try:
                company_id = int(company_id)
            except (TypeError, ValueError):
                return jsonify({"error": "company_id invalide."}), 400
            membership = CompanyMembership.query.filter_by(
                company_id=company_id,
                artisan_id=request.artisan_id,
            ).first()
            if membership is None:
                return jsonify({"error": "Vous devez demander le rattachement à cette entreprise avant de l'associer."}), 403
        ws_type = "company" if company_id is not None else "personal"
        ws = Workspace(
            name=name[:160],
            workspace_type=ws_type,
            owner_artisan_id=request.artisan_id,
            company_id=company_id,
        )
        db.session.add(ws)
        db.session.flush()
        log_audit_event(
            "workspace_created",
            actor_artisan_id=request.artisan_id,
            target_type="workspace",
            target_id=ws.id,
            context_workspace_id=ws.id,
            details={"workspace_type": ws_type},
        )
        db.session.commit()
        return jsonify({"id": ws.id, "name": ws.name, "workspace_type": ws.workspace_type}), 201

    # ---------- Equipes d'abonnement & Sieges ----------
    @app.get("/api/teams/me")
    @require_artisan
    def list_my_teams():
        memberships = TeamMembership.query.filter_by(artisan_id=request.artisan_id, status="active").all()
        teams_out = []
        for m in memberships:
            team = db.session.get(SubscriptionTeam, m.team_id)
            if not team:
                continue
            team_data = {
                "id": team.id,
                "name": team.name,
                "plan_code": team.plan_code,
                "status": team.status,
                "role": m.role,
                "seats": _compute_team_seat_status(team),
            }
            if m.role in ("owner", "billing_admin"):
                team_members = (
                    TeamMembership.query.filter_by(
                        team_id=team.id,
                        status="active",
                    )
                    .all()
                )
                artisans = {
                    artisan.id: artisan
                    for artisan in Artisan.query.filter(
                        Artisan.id.in_([member.artisan_id for member in team_members])
                    ).all()
                } if team_members else {}
                team_data["members"] = [
                    {
                        "id": member.id,
                        "artisan_id": member.artisan_id,
                        "name": (artisans[member.artisan_id].nom or ""),
                        "email": artisans[member.artisan_id].email,
                        "role": member.role,
                    }
                    for member in team_members
                    if member.artisan_id in artisans
                ]
                team_data["pending_invitations"] = [
                    {
                        "id": invitation.id,
                        "email": invitation.email,
                        "role": invitation.role,
                        "expires_at": invitation.expires_at.isoformat(),
                    }
                    for invitation in TeamInvitation.query.filter(
                        TeamInvitation.team_id == team.id,
                        TeamInvitation.status == "pending",
                        TeamInvitation.expires_at > _utcnow(),
                    ).all()
                ]
            teams_out.append(team_data)
        return jsonify({
            "teams": teams_out,
            "entitlements": get_combined_rights_for_artisan(request.artisan_id),
        })

    @app.post("/api/teams/<int:team_id>/invitations")
    @require_artisan
    @user_rate_limit("30 per hour")
    def create_team_invitation(team_id: int):
        team = (
            SubscriptionTeam.query.filter_by(id=team_id)
            .with_for_update()
            .first()
        )
        if team is None:
            return jsonify({"error": "Equipe introuvable."}), 404
        if not _team_is_active(team):
            return jsonify({"error": "L'abonnement d'équipe n'est pas actif."}), 403
        actor = TeamMembership.query.filter_by(
            team_id=team_id, artisan_id=request.artisan_id, status="active"
        ).first()
        if actor is None or actor.role not in ("owner", "billing_admin"):
            return jsonify({"error": "Droits insuffisants pour inviter un membre."}), 403
        body = request.get_json(silent=True) or {}
        email = str(body.get("email") or "").strip().lower()
        if not email or "@" not in email:
            return jsonify({"error": "Adresse e-mail valide requise."}), 400
        role = str(body.get("role") or "member").strip().lower()
        if role not in ("billing_admin", "member"):
            return jsonify({"error": "Role invalide."}), 400
        if TeamInvitation.query.filter_by(
            team_id=team_id,
            email=email,
            status="pending",
        ).filter(TeamInvitation.expires_at > _utcnow()).first():
            return jsonify({"error": "Une invitation est déjà en attente pour cette adresse."}), 409
        is_test_mode = bool(app.testing) and os.environ.get(
            "IS_TEST_MODE", ""
        ).strip().lower() in {"1", "true", "yes"}
        if not is_test_mode and (
            not invitation_email_sender or not frontend_url
        ):
            return jsonify({"error": "L'envoi des invitations par e-mail n'est pas configuré."}), 503

        seat_status = _compute_team_seat_status(team)
        if not seat_status["can_invite"]:
            return jsonify({"error": "Capacite de sieges atteinte.", "seats": seat_status}), 403

        raw_token, token_hash = generate_invitation_token()
        inv = TeamInvitation(
            team_id=team_id,
            email=email,
            role=role,
            token_hash=token_hash,
            status="pending",
            invited_by_artisan_id=request.artisan_id,
            expires_at=_utcnow() + timedelta(days=7),
        )
        db.session.add(inv)
        db.session.flush()
        log_audit_event(
            "team_invitation_created",
            actor_artisan_id=request.artisan_id,
            target_type="team_invitation",
            target_id=inv.id,
            details={"team_id": team_id, "role": role},
        )
        db.session.commit()
        if not is_test_mode:
            invitation_url = (
                f"{str(frontend_url).rstrip('/')}/team-invitation.html"
                f"#token={quote(raw_token)}"
            )
            email_html = (
                f"<p>Vous êtes invité à rejoindre l'équipe "
                f"<strong>{escape(team.name)}</strong> sur BâtiSwift.</p>"
                f'<p><a href="{escape(invitation_url, quote=True)}">'
                "Accepter l'invitation</a></p>"
            )
            try:
                delivered = invitation_email_sender(
                    email,
                    "Invitation à rejoindre une équipe BâtiSwift",
                    email_html,
                )
            except Exception:
                app.logger.exception("Échec de l'envoi d'une invitation d'équipe.")
                delivered = False
            if not delivered:
                inv.status = "delivery_failed"
                log_audit_event(
                    "team_invitation_delivery_failed",
                    actor_artisan_id=request.artisan_id,
                    target_type="team_invitation",
                    target_id=inv.id,
                    details={"team_id": team_id},
                )
                db.session.commit()
                return jsonify({"error": "L'e-mail d'invitation n'a pas pu être envoyé."}), 503
        return jsonify({
            "invitation_id": inv.id,
            "team_id": team_id,
            "email": email,
            "role": role,
            "status": inv.status,
            "expires_at": inv.expires_at.isoformat(),
            "invite_token_once": raw_token if is_test_mode else None,
            "seats": _compute_team_seat_status(team),
        }), 201

    @app.post("/api/teams/invitations/accept")
    @require_artisan
    def accept_team_invitation():
        body = request.get_json(silent=True) or {}
        raw_token = str(body.get("token") or "").strip()
        if not raw_token:
            return jsonify({"error": "Jeton d'invitation requis."}), 400
        inv = (
            TeamInvitation.query.filter_by(
                token_hash=hash_invitation_token(raw_token)
            )
            .with_for_update()
            .first()
        )
        if inv is None or inv.status != "pending" or inv.expires_at <= _utcnow():
            return jsonify({"error": "Invitation invalide ou expiree."}), 404
        artisan = db.session.get(Artisan, request.artisan_id)
        if artisan is None or artisan.email.strip().lower() != inv.email.strip().lower():
            return jsonify({"error": "Cette invitation ne correspond pas a votre compte."}), 403
        team = (
            SubscriptionTeam.query.filter_by(id=inv.team_id)
            .with_for_update()
            .first()
        )
        if team is None:
            return jsonify({"error": "Equipe introuvable."}), 404
        if not _team_is_active(team):
            return jsonify({"error": "L'abonnement d'équipe n'est pas actif."}), 403

        existing = TeamMembership.query.filter_by(team_id=team.id, artisan_id=artisan.id).first()
        if existing and existing.status == "active":
            inv.status = "accepted"
            inv.accepted_by_artisan_id = artisan.id
            db.session.commit()
            return jsonify({"ok": True, "already_member": True, "team_id": team.id})

        seat_status = _compute_team_seat_status(team)
        if seat_status["occupied_seats"] - 1 >= seat_status["seat_limit"]:
            return jsonify({
                "error": "La capacité actuelle de l'équipe ne permet plus d'accepter cette invitation.",
                "seats": seat_status,
            }), 403

        if existing is None:
            db.session.add(
                TeamMembership(team_id=team.id, artisan_id=artisan.id, role=inv.role, status="active")
            )
        else:
            existing.status = "active"
            existing.role = inv.role
            existing.ended_at = None
        inv.status = "accepted"
        inv.accepted_by_artisan_id = artisan.id
        log_audit_event(
            "team_invitation_accepted",
            actor_artisan_id=artisan.id,
            target_type="subscription_team",
            target_id=team.id,
            details={"invitation_id": inv.id, "role": inv.role},
        )
        db.session.commit()
        return jsonify({
            "ok": True,
            "team_id": team.id,
            "entitlements": get_combined_rights_for_artisan(artisan.id),
        })

    @app.post("/api/teams/<int:team_id>/leave")
    @require_artisan
    def leave_team(team_id: int):
        membership = TeamMembership.query.filter_by(
            team_id=team_id, artisan_id=request.artisan_id, status="active"
        ).first()
        if membership is None:
            return jsonify({"error": "Appartenance active introuvable."}), 404
        if membership.role == "owner":
            return jsonify({"error": "Le proprietaire doit transferer ou resilier l'equipe avant de la quitter."}), 400
        membership.status = "left"
        membership.ended_at = _utcnow()
        log_audit_event(
            "team_member_left",
            actor_artisan_id=request.artisan_id,
            target_type="subscription_team",
            target_id=team_id,
        )
        db.session.commit()
        # L'abonnement personnel Solo et le compte de l'utilisateur restent intacts.
        return jsonify({
            "ok": True,
            "entitlements": get_combined_rights_for_artisan(request.artisan_id),
        })

    @app.delete("/api/teams/<int:team_id>/members/<int:member_id>")
    @require_artisan
    def remove_team_member(team_id: int, member_id: int):
        actor = TeamMembership.query.filter_by(
            team_id=team_id, artisan_id=request.artisan_id, status="active"
        ).first()
        if actor is None or actor.role not in ("owner", "billing_admin"):
            return jsonify({"error": "Droits insuffisants."}), 403
        target = TeamMembership.query.filter_by(id=member_id, team_id=team_id, status="active").first()
        if target is None:
            return jsonify({"error": "Membre introuvable."}), 404
        if target.role == "owner":
            return jsonify({"error": "Impossible de retirer le proprietaire."}), 400
        target.status = "removed"
        target.ended_at = _utcnow()
        log_audit_event(
            "team_member_removed",
            actor_artisan_id=request.artisan_id,
            target_type="subscription_team",
            target_id=team_id,
            details={"removed_artisan_id": target.artisan_id},
        )
        db.session.commit()
        return jsonify({"ok": True})

    # ---------- Supervision Admin (X-Admin-Secret) ----------
    @app.get("/api/admin/companies")
    def admin_list_companies():
        auth_err = _require_admin_secret()
        if auth_err is not None:
            return auth_err
        rows = CompanyEntity.query.order_by(CompanyEntity.updated_at.desc()).limit(200).all()
        return jsonify({
            "companies": [
                {
                    "id": c.id,
                    "legal_name": c.legal_name,
                    "country_code": c.country_code,
                    "activity_status": c.activity_status,
                    "verification_status": c.verification_status,
                    "merged_into_id": c.merged_into_id,
                    "updated_at": c.updated_at.isoformat(),
                }
                for c in rows
            ]
        })

    @app.post("/api/admin/companies/merge")
    def admin_merge_companies():
        auth_err = _require_admin_secret()
        if auth_err is not None:
            return auth_err
        body = request.get_json(silent=True) or {}
        src_id = body.get("source_company_id")
        dst_id = body.get("target_company_id")
        reason = str(body.get("reason") or "").strip()
        if not src_id or not dst_id or src_id == dst_id or not reason:
            return jsonify({"error": "source_company_id, target_company_id distincts et reason requis."}), 400
        src = db.session.get(CompanyEntity, int(src_id))
        dst = db.session.get(CompanyEntity, int(dst_id))
        if not src or not dst:
            return jsonify({"error": "Entreprise introuvable."}), 404
        src.merged_into_id = dst.id
        src.verification_status = "merged"
        db.session.add(
            CompanyMergeAudit(
                source_company_id=src.id,
                target_company_id=dst.id,
                actor_type="admin",
                actor_id=str(body.get("actor_id") or "admin"),
                reason=reason,
            )
        )
        log_audit_event(
            "company_merged",
            actor_type="admin",
            target_type="company",
            target_id=dst.id,
            details={"source_company_id": src.id, "reason": reason},
        )
        db.session.commit()
        return jsonify({"ok": True, "source_company_id": src.id, "target_company_id": dst.id})

    @app.get("/api/admin/teams")
    def admin_list_teams():
        auth_err = _require_admin_secret()
        if auth_err is not None:
            return auth_err
        teams = SubscriptionTeam.query.order_by(SubscriptionTeam.created_at.desc()).limit(200).all()
        return jsonify({
            "teams": [
                {
                    "id": t.id,
                    "name": t.name,
                    "owner_artisan_id": t.owner_artisan_id,
                    "plan_code": t.plan_code,
                    "status": t.status,
                    "seats": _compute_team_seat_status(t),
                }
                for t in teams
            ]
        })

    @app.get("/api/admin/ecosystem/audit")
    def admin_ecosystem_audit():
        auth_err = _require_admin_secret()
        if auth_err is not None:
            return auth_err
        events = EcosystemAuditEvent.query.order_by(EcosystemAuditEvent.created_at.desc()).limit(200).all()
        return jsonify({
            "events": [
                {
                    "id": e.id,
                    "action": e.action,
                    "actor_type": e.actor_type,
                    "actor_artisan_id": e.actor_artisan_id,
                    "target_type": e.target_type,
                    "target_id": e.target_id,
                    "details": json.loads(e.details_json or "{}"),
                    "created_at": e.created_at.isoformat(),
                }
                for e in events
            ]
        })
