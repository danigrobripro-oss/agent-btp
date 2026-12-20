"""Tests du serveur Pro complet avec client Flask (pas de serveur réel requis).

Teste le flow complet des actions en attente et leur exécution dans Laz.
Prérequis : Laz doit tourner sur http://127.0.0.1:8000 avec les données de test.
Les secrets sont générés dynamiquement pour les tests.
Lance: python test_pro_server.py
"""
import os
import sys
import json
import secrets
from datetime import datetime, timedelta, timezone

# Configuration Pro avec SQLite fichier temporaire et secrets générés
_BASE = os.path.dirname(os.path.abspath(__file__))
_test_db = os.path.join(_BASE, "test_pro_server.db")
if os.path.exists(_test_db):
    os.remove(_test_db)

# Secrets de test générés dynamiquement (jamais commités)
TEST_SECRET = secrets.token_urlsafe(48)
TEST_JWT_SECRET = secrets.token_urlsafe(48)
TEST_LAZ_SECRET = "test-secret-32-chars-minimum-for-laz!!"

os.environ["DATABASE_URL"] = f"sqlite:///{_test_db}"
os.environ["SECRET_KEY"] = TEST_SECRET
os.environ["JWT_SECRET"] = TEST_JWT_SECRET
os.environ["LAZ_API_URL"] = "http://127.0.0.1:8000"
os.environ["LAZ_CLIENT_ID"] = "batiswift-pro"
os.environ["LAZ_CLIENT_SECRET"] = TEST_LAZ_SECRET
os.environ["GEMINI_API_KEY"] = ""
os.environ["AI_PROVIDER"] = ""

sys.path.insert(0, _BASE)

# Forcer UTF-8
if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from flask import Flask
import jwt as pyjwt
import requests

from database import db, Artisan
from pro_models import ProPendingAction

# JWT secret Laz de test (doit correspondre à celui du serveur Laz de test)
LAZ_TEST_JWT_SECRET = "test-jwt-secret-key-32-chars-minimum!!"


def create_test_app():
    """Crée une app Flask de test avec les routes d'actions Pro."""
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = os.environ["DATABASE_URL"]
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["SECRET_KEY"] = TEST_SECRET
    db.init_app(app)

    with app.app_context():
        db.create_all()
        artisan = Artisan(
            nom="Test Pro User",
            email="pro@test.fr",
            telephone="0600000000",
            ville="Paris",
            role="artisan",
            confirmed=True,
            plan="pro",
            subscription_active=True,
        )
        artisan.set_password(secrets.token_urlsafe(16))
        db.session.add(artisan)
        db.session.commit()
        print(f"Artisan de test créé: id={artisan.id}")

    from functools import wraps
    from flask import jsonify, request

    def mock_require_pro(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            auth = request.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                return jsonify({"error": "Token manquant"}), 401
            try:
                payload = pyjwt.decode(auth[7:], TEST_JWT_SECRET, algorithms=["HS256"])
                request.artisan_id = int(payload.get("sub"))
            except Exception:
                return jsonify({"error": "Token invalide"}), 401
            return f(*args, **kwargs)
        return decorated

    from laz_connector import (
        LazConnectorError, LazDelegatedToken,
        laz_create_task, laz_create_quote, laz_create_expense, laz_update_project,
    )

    @app.route("/api/pro/v1/actions", methods=["GET"])
    @mock_require_pro
    def list_actions():
        actions = ProPendingAction.query.filter_by(
            artisan_id=request.artisan_id,
        ).order_by(ProPendingAction.created_at.desc()).limit(20).all()
        return jsonify({
            "actions": [a.to_dict(include_params=False) for a in actions],
            "total": len(actions),
        })

    @app.route("/api/pro/v1/actions/<int:action_id>/confirm", methods=["POST"])
    @mock_require_pro
    def confirm_action(action_id):
        action = ProPendingAction.query.filter_by(
            id=action_id, artisan_id=request.artisan_id,
        ).first()
        if not action:
            return jsonify({"error": "Action introuvable"}), 404
        if action.status != "pending":
            if action.status == "executed" and action.result_json:
                return jsonify({"success": True, "already_executed": True, "action": action.to_dict()})
            return jsonify({"error": f"Action déjà {action.status}"}), 409
        if action.is_expired():
            action.status = "expired"
            db.session.commit()
            return jsonify({"error": "Action expirée"}), 410

        delegated = LazDelegatedToken(
            access_token=action.delegated_token,
            company_id=action.laz_company_id,
            user_id="",
            scopes=action.scopes(),
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        params = action.params()
        try:
            if action.action_type == "create_task":
                result = laz_create_task(delegated, params, action.idempotency_key)
            elif action.action_type == "create_quote":
                result = laz_create_quote(delegated, params, action.idempotency_key)
            elif action.action_type == "create_expense":
                result = laz_create_expense(delegated, params, action.idempotency_key)
            elif action.action_type == "update_project":
                pid = params.pop("project_id", None)
                result = laz_update_project(delegated, pid, params, action.idempotency_key)
            else:
                raise LazConnectorError(f"Type non supporté: {action.action_type}")
            action.status = "executed"
            action.result_json = json.dumps(result, ensure_ascii=False, default=str)
            db.session.commit()
            return jsonify({"success": True, "action": action.to_dict(), "laz_result": result})
        except LazConnectorError as exc:
            action.status = "failed"
            action.error_message = str(exc)
            db.session.commit()
            return jsonify({"success": False, "error": str(exc)}), 502

    @app.route("/api/pro/v1/actions/<int:action_id>/cancel", methods=["POST"])
    @mock_require_pro
    def cancel_action(action_id):
        action = ProPendingAction.query.filter_by(
            id=action_id, artisan_id=request.artisan_id,
        ).first()
        if not action:
            return jsonify({"error": "Action introuvable"}), 404
        if action.status != "pending":
            return jsonify({"error": f"Action déjà {action.status}"}), 409
        action.status = "cancelled"
        db.session.commit()
        return jsonify({"success": True, "action": action.to_dict(include_params=False)})

    return app


def make_pro_token(artisan_id: int) -> str:
    payload = {
        "sub": str(artisan_id),
        "iat": int(datetime.now(timezone.utc).timestamp()),
        "exp": int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()),
    }
    return pyjwt.encode(payload, TEST_JWT_SECRET, algorithm="HS256")


def get_laz_auth_code(user_id: str, company_id: str, scopes: list) -> str:
    """Obtient un code d'autorisation Laz (simule le frontend Laz)."""
    laz_jwt = pyjwt.encode({
        "sub": user_id, "cid": company_id, "role": "owner", "type": "access",
        "iat": int(datetime.now(timezone.utc).timestamp()),
        "exp": int((datetime.now(timezone.utc) + timedelta(minutes=30)).timestamp()),
    }, LAZ_TEST_JWT_SECRET, algorithm="HS256")
    r = requests.post(
        "http://127.0.0.1:8000/api/v1/integrations/pro/authorize",
        headers={"Authorization": f"Bearer {laz_jwt}"},
        json={"pro_client_id": "batiswift-pro", "scopes": scopes},
    )
    assert r.status_code == 201, f"Authorize failed: {r.text}"
    return r.json()["authorization_code"]


def run_tests():
    print("=== Tests serveur Pro complet ===\n")

    app = create_test_app()
    client = app.test_client()

    with app.app_context():
        artisan = Artisan.query.filter_by(email="pro@test.fr").first()
        artisan_id = artisan.id

    token = make_pro_token(artisan_id)
    headers = {"Authorization": f"Bearer {token}"}

    # Test 1: Créer une action en attente avec un vrai jeton délégué Laz
    print("Test 1: Création d'une action en attente")
    with app.app_context():
        from laz_connector import get_delegated_token_from_code
        scopes = ["tasks:write", "projects:read"]
        code = get_laz_auth_code("usr_owner_a", "cmp_entreprise_a", scopes)
        delegated = get_delegated_token_from_code(code, "cmp_entreprise_a")
        pending = ProPendingAction(
            artisan_id=artisan_id,
            laz_company_id="cmp_entreprise_a",
            delegated_token=delegated.access_token,
            delegated_scopes_json=json.dumps(delegated.scopes),
            action_type="create_task",
            params_json=json.dumps({
                "title": "Test tâche depuis Pro",
                "notes": "Tâche créée par test Pro",
                "status": "À faire",
                "priority": "medium",
            }),
            idempotency_key=f"pro-test-{secrets.token_hex(8)}",
            status="pending",
            expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=15),
        )
        db.session.add(pending)
        db.session.commit()
        action_id = pending.id
        print(f"  OK: Action en attente créée, id={action_id}")

    # Test 2: Lister les actions
    print("\nTest 2: Liste des actions en attente")
    r = client.get("/api/pro/v1/actions", headers=headers)
    assert r.status_code == 200, f"Attendu 200, obtenu {r.status_code}"
    data = r.get_json()
    assert data["total"] >= 1
    print(f"  OK: {data['total']} action(s) en attente")

    # Test 3: Confirmer et exécuter l'action dans Laz
    print("\nTest 3: Confirmation et exécution dans Laz")
    r = client.post(f"/api/pro/v1/actions/{action_id}/confirm", headers=headers)
    print(f"  Status: {r.status_code}")
    if r.status_code == 200:
        data = r.get_json()
        print(f"  Succès: {data.get('success')}")
        if data.get("laz_result"):
            result_str = json.dumps(data["laz_result"], ensure_ascii=False)
            print(f"  Résultat Laz: {result_str[:200]}...")
        print("  OK: Action exécutée dans Laz")
    else:
        print(f"  Erreur: {r.get_json()}")

    # Test 4: Idempotence - reconfirmer la même action
    print("\nTest 4: Idempotence (reconfirmation)")
    r = client.post(f"/api/pro/v1/actions/{action_id}/confirm", headers=headers)
    assert r.status_code == 200
    data = r.get_json()
    assert data.get("already_executed") is True
    print("  OK: Reconfirmation retourne le résultat cached (idempotence)")

    # Test 5: Annulation d'une nouvelle action
    print("\nTest 5: Annulation d'une action")
    with app.app_context():
        pending2 = ProPendingAction(
            artisan_id=artisan_id,
            laz_company_id="cmp_entreprise_a",
            delegated_token="fake-token",
            delegated_scopes_json="[]",
            action_type="create_task",
            params_json="{}",
            status="pending",
            expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=15),
        )
        db.session.add(pending2)
        db.session.commit()
        action_id2 = pending2.id
    r = client.post(f"/api/pro/v1/actions/{action_id2}/cancel", headers=headers)
    assert r.status_code == 200
    print("  OK: Action annulée")

    # Test 6: Action d'un autre artisan refusée
    print("\nTest 6: Action d'un autre artisan refusée")
    other_token = make_pro_token(artisan_id + 999)
    r = client.post(f"/api/pro/v1/actions/{action_id2}/confirm",
                    headers={"Authorization": f"Bearer {other_token}"})
    assert r.status_code == 404, f"Attendu 404, obtenu {r.status_code}"
    print("  OK: Action d'un autre artisan introuvable (404)")

    # Test 7: Action expirée
    print("\nTest 7: Action expirée")
    with app.app_context():
        pending3 = ProPendingAction(
            artisan_id=artisan_id,
            laz_company_id="cmp_entreprise_a",
            delegated_token="fake",
            delegated_scopes_json="[]",
            action_type="create_task",
            params_json="{}",
            status="pending",
            expires_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1),
        )
        db.session.add(pending3)
        db.session.commit()
        action_id3 = pending3.id
    r = client.post(f"/api/pro/v1/actions/{action_id3}/confirm", headers=headers)
    assert r.status_code == 410, f"Attendu 410, obtenu {r.status_code}"
    print("  OK: Action expirée refusée (410)")

    print("\n=== Tous les tests serveur Pro sont passés ===")


if __name__ == "__main__":
    run_tests()
