"""Vérification MANUELLE d'un appel réel Cloudflare Workers AI (forfait gratuit).

Pré-requis : renseigner CLOUDFLARE_API_TOKEN et CLOUDFLARE_ACCOUNT_ID dans le
.env local (ils existent déjà sur Render). Ne jamais coller ces valeurs dans
le chat, les logs ou Git.

Usage : python tests/cloudflare_real_check.py
N'affiche jamais le token ; n'affiche que le modèle utilisé et sa réponse.
"""
import os
import sys

from dotenv import load_dotenv

load_dotenv()

token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
if not token or not account:
    print("CLOUDFLARE_API_TOKEN / CLOUDFLARE_ACCOUNT_ID absents du .env local : "
          "ajoute-les pour permettre l'appel réel.")
    sys.exit(1)

from ai_providers import (  # noqa: E402
    CloudflareAdapter,
    ProviderAuthError,
    ProviderNotConfigured,
    ProviderQuotaError,
    ProviderUnavailableError,
)

adapter = CloudflareAdapter()
print(f"Modèle configuré : {adapter.model}")
try:
    response = adapter.generate(
        ["Réponds en une phrase en français pour confirmer que tu fonctionnes."],
        want_json=False,
    )
except (ProviderNotConfigured, ProviderAuthError, ProviderQuotaError,
        ProviderUnavailableError) as exc:
    print(f"Appel Cloudflare en échec (message sûr) : {exc}")
    sys.exit(2)

print(f"Fournisseur : {response.provider}")
print(f"Réponse du modèle : {response.text}")
print("Appel réel Cloudflare Workers AI : OK")
