"""Tests d'intégration Pro ↔ Laz.

Vérifie la syntaxe, les imports et la logique de base du connecteur.
Les tests HTTP réels nécessitent les serveurs Laz et Pro en cours d'exécution.
"""
import sys
import os
import py_compile

_BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # agent-btp/
_DOWNLOADS = os.path.dirname(_BASE)  # Downloads/
sys.path.insert(0, _BASE)

print("=== Test 1: Syntaxe des fichiers modifiés ===")

files_to_check = [
    os.path.join(_DOWNLOADS, "BatiSwift-Laz", "BatiSwift-Laz-GitHub", "backend", "app", "models", "pro_integration.py"),
    os.path.join(_DOWNLOADS, "BatiSwift-Laz", "BatiSwift-Laz-GitHub", "backend", "app", "api", "v1", "pro_integration.py"),
    os.path.join(_DOWNLOADS, "BatiSwift-Laz", "BatiSwift-Laz-GitHub", "backend", "app", "core", "config.py"),
    os.path.join(_DOWNLOADS, "BatiSwift-Laz", "BatiSwift-Laz-GitHub", "backend", "alembic", "versions", "0002_pro_integration.py"),
    os.path.join(_BASE, "laz_connector.py"),
    os.path.join(_BASE, "pro_routes.py"),
]

for f in files_to_check:
    if not os.path.exists(f):
        print(f"  SKIP: {f} (fichier Laz externe absent)")
        continue
    try:
        py_compile.compile(f, doraise=True)
        print(f"  OK: {os.path.basename(f)}")
    except py_compile.PyCompileError as e:
        print(f"  ERREUR: {f}: {e}")
        sys.exit(1)

print("\n=== Test 2: Imports du connecteur Laz ===")
try:
    import laz_connector
    print("  OK: laz_connector importé")
    print(f"  LAZ_API_URL: {laz_connector.LAZ_API_URL}")
    print(f"  LAZ_CLIENT_ID: {laz_connector.LAZ_CLIENT_ID}")
    print(f"  READ_SCOPES: {len(laz_connector.READ_SCOPES)} scopes")
    print(f"  WRITE_SCOPES: {len(laz_connector.WRITE_SCOPES)} scopes")
except ImportError as e:
    print(f"  ERREUR: {e}")
    sys.exit(1)

print("\n=== Test 3: Classes et exceptions du connecteur ===")
try:
    from datetime import datetime, timezone
    token = laz_connector.LazDelegatedToken(
        access_token="test",
        company_id="cmp_test",
        user_id="usr_test",
        scopes=["projects:read"],
        expires_at=datetime.now(timezone.utc),
    )
    print(f"  OK: LazDelegatedToken créé")
    print(f"  is_expired(): {token.is_expired()}")
    print(f"  has_scope('projects:read'): {token.has_scope('projects:read')}")
    print(f"  has_scope('projects:write'): {token.has_scope('projects:write')}")
except Exception as e:
    print(f"  ERREUR: {e}")
    sys.exit(1)

print("\n=== Test 4: Fonctions du connecteur ===")
functions_to_check = [
    "get_laz_capabilities",
    "exchange_laz_code",
    "get_delegated_token_from_code",
    "laz_list_projects",
    "laz_get_project",
    "laz_get_profitability",
    "laz_list_quotes",
    "laz_create_quote",
    "laz_list_invoices",
    "laz_list_purchases",
    "laz_list_expenses",
    "laz_list_tasks",
    "laz_create_task",
    "laz_list_contacts",
    "laz_get_dashboard_summary",
    "laz_search",
]

for func_name in functions_to_check:
    if hasattr(laz_connector, func_name):
        print(f"  OK: {func_name}")
    else:
        print(f"  MANQUANT: {func_name}")
        sys.exit(1)

print("\n=== Test 5: Pas de cache de jetons (lot D) ===")
# Le cache jwt-keyé a été supprimé : le seul flow actif est l'échange de code
# à usage unique (get_delegated_token_from_code), sans mise en cache.
assert not hasattr(laz_connector, "_token_cache")
assert not hasattr(laz_connector, "clear_token_cache")
print("  OK: aucun cache de jetons dans le connecteur")

print("\n=== Tous les tests de syntaxe et imports sont passés ===")
print("\nPour des tests HTTP réels, lancez :")
print("  1. Laz: cd BatiSwift-Laz/BatiSwift-Laz-GitHub/backend && uvicorn app.main:app --reload")
print("  2. Pro: cd agent-btp && python agent.py")
print("  3. Puis testez /api/pro/v1/integrations/laz/test avec un jeton Laz valide")
