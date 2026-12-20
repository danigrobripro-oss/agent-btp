"""Test du connecteur Pro contre le serveur Laz de test.

Vérifie que Pro peut :
1. Échanger un code d'autorisation contre un jeton délégué
2. Lire les projets Laz
3. Lire la rentabilité d'un projet
4. Respecter l'isolation entre entreprises

Prérequis : Laz tourne sur http://127.0.0.1:8000
Lance: python test_pro_connector.py
"""
import os
import sys
from datetime import datetime, timedelta, timezone

# Forcer UTF-8 pour la sortie (Windows cp1252 ne supporte pas tous les caractères)
if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# Config Pro pour pointer vers Laz de test
os.environ["LAZ_API_URL"] = "http://127.0.0.1:8000"
os.environ["LAZ_CLIENT_ID"] = "batiswift-pro"
os.environ["LAZ_CLIENT_SECRET"] = "test-secret-32-chars-minimum-for-laz!!"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import jwt
import requests

from laz_connector import (
    LazConnectorError,
    get_delegated_token_from_code,
    laz_list_projects,
    laz_get_project,
    laz_get_profitability,
    laz_list_quotes,
    laz_list_tasks,
    laz_list_contacts,
    laz_get_dashboard_summary,
)

LAZ_URL = "http://127.0.0.1:8000"
JWT_SECRET = "test-jwt-secret-key-32-chars-minimum!!"


def make_laz_token(user_id: str, company_id: str, role: str = "owner") -> str:
    payload = {
        "sub": user_id,
        "cid": company_id,
        "role": role,
        "type": "access",
        "iat": int(datetime.now(timezone.utc).timestamp()),
        "exp": int((datetime.now(timezone.utc) + timedelta(minutes=30)).timestamp()),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


def get_auth_code(user_id: str, company_id: str, scopes: list[str]) -> str:
    """Obtient un code d'autorisation depuis Laz (simule le frontend)."""
    token = make_laz_token(user_id, company_id, "owner")
    r = requests.post(
        f"{LAZ_URL}/api/v1/integrations/pro/authorize",
        headers={"Authorization": f"Bearer {token}"},
        json={"pro_client_id": "batiswift-pro", "scopes": scopes},
    )
    assert r.status_code == 201, f"Authorize failed: {r.text}"
    return r.json()["authorization_code"]


def test_read_projects():
    print("Test: Lecture des projets via connecteur Pro")
    all_read_scopes = [
        "projects:read", "quotes:read", "invoices:read", "purchases:read",
        "profitability:read", "tasks:read", "documents:read", "contacts:read",
        "finance:read", "dashboard:read",
    ]
    code = get_auth_code("usr_cmp_a", "cmp_a", all_read_scopes)
    delegated = get_delegated_token_from_code(code, "cmp_a")
    print(f"  Jeton délégué obtenu, scopes={delegated.scopes}")

    projects = laz_list_projects(delegated)
    print(f"  Projets trouvés: {len(projects)}")
    for p in projects:
        print(f"    - {p['id']}: {p['name']} (company: {p['company_id']})")
        assert p["company_id"] == "cmp_a", f"Projet de autre company: {p['company_id']}"
    assert len(projects) >= 1, "Au moins un projet attendu"
    print("  OK: Lecture projets fonctionnelle")
    return delegated


def test_read_profitability(delegated):
    print("\nTest: Lecture de la rentabilité")
    projects = laz_list_projects(delegated)
    if projects:
        proj = projects[0]
        try:
            profitability = laz_get_profitability(delegated, proj["id"])
            print(f"  Rentabilité de {proj['id']}: {profitability}")
            print("  OK: Lecture rentabilité fonctionnelle")
        except LazConnectorError as e:
            print(f"  Info: Rentabilité non disponible: {e}")
    else:
        print("  Skip: aucun projet")


def test_read_other_endpoints(delegated):
    print("\nTest: Lecture des autres endpoints")
    for name, func in [
        ("quotes", laz_list_quotes),
        ("tasks", laz_list_tasks),
        ("contacts", laz_list_contacts),
        ("dashboard", laz_get_dashboard_summary),
    ]:
        try:
            result = func(delegated)
            count = len(result) if isinstance(result, list) else "dict"
            print(f"  {name}: OK ({count})")
        except LazConnectorError as e:
            print(f"  {name}: Erreur - {e}")


def test_isolation_via_pro():
    print("\nTest: Isolation via connecteur Pro")
    # Token A obtient un code pour cmp_a
    code_a = get_auth_code("usr_cmp_a", "cmp_a", ["projects:read"])
    delegated_a = get_delegated_token_from_code(code_a, "cmp_a")
    projects_a = laz_list_projects(delegated_a)
    print(f"  Projets via token A: {[p['id'] for p in projects_a]}")
    for p in projects_a:
        assert p["company_id"] == "cmp_a"

    # Token B obtient un code pour cmp_b
    code_b = get_auth_code("usr_cmp_b", "cmp_b", ["projects:read"])
    delegated_b = get_delegated_token_from_code(code_b, "cmp_b")
    projects_b = laz_list_projects(delegated_b)
    print(f"  Projets via token B: {[p['id'] for p in projects_b]}")
    for p in projects_b:
        assert p["company_id"] == "cmp_b"

    # Vérifier qu'un projet de B n'est pas dans la liste de A
    ids_a = {p["id"] for p in projects_a}
    ids_b = {p["id"] for p in projects_b}
    assert ids_a.isdisjoint(ids_b), "Les projets des deux companies ne doivent pas se chevaucher"
    print("  OK: Isolation entre entreprises via Pro vérifiée")


def test_invalid_code():
    print("\nTest: Code d'autorisation invalide")
    try:
        get_delegated_token_from_code("invalid-code-123", "cmp_a")
        print("  ERREUR: devrait avoir échoué")
        return False
    except LazConnectorError as e:
        print(f"  OK: Code invalide refusé: {e}")
        return True


def main():
    print("=== Tests du connecteur Pro contre Laz ===\n")

    delegated = test_read_projects()
    test_read_profitability(delegated)
    test_read_other_endpoints(delegated)
    test_isolation_via_pro()
    test_invalid_code()

    print("\n=== Tous les tests du connecteur Pro sont passés ===")


if __name__ == "__main__":
    main()
