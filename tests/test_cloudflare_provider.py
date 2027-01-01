"""Tests du fournisseur Cloudflare Workers AI et de son routage (agent Pro).

Aucun appel réseau réel : requests.post est mocké. Les secrets utilisés sont
des valeurs factices ("test-token"), jamais de vraies clés.
"""
import os
from unittest.mock import patch

import pytest
import requests

import ai_services
from ai_providers import (
    CloudflareAdapter,
    ProviderAuthError,
    ProviderNotConfigured,
    ProviderQuotaError,
    ProviderUnavailableError,
    create_providers,
    provider_configurations,
    selected_provider_names,
)
from ai_services import AIUnavailable

CLOUDFLARE_ENV = {
    "CLOUDFLARE_API_TOKEN": "test-token-factice",
    "CLOUDFLARE_ACCOUNT_ID": "abc123def456",
    "CLOUDFLARE_AI_MODEL": "@cf/meta/llama-3.1-8b-instruct-fp16",
    "AI_PROVIDER": "",
    "GEMINI_API_KEY": "",
    "OPENAI_COMPATIBLE_BASE_URL": "",
    "OPENAI_COMPATIBLE_API_KEY": "",
    "OPENAI_COMPATIBLE_MODEL": "",
}


def _response(status=200, payload=None, raise_exc=None):
    resp = type("Response", (), {})()
    resp.status_code = status
    resp.json = lambda: payload if payload is not None else {}
    if raise_exc is not None:
        def _raise():
            raise raise_exc
        resp.raise_for_status = _raise
    else:
        resp.raise_for_status = lambda: None
    return resp


def test_cloudflare_endpoint_et_authentification():
    with patch.dict(os.environ, CLOUDFLARE_ENV):
        adapter = CloudflareAdapter()
        endpoint = adapter._endpoint()
    assert endpoint == (
        "https://api.cloudflare.com/client/v4/accounts/abc123def456/ai/run/"
        "@cf/meta/llama-3.1-8b-instruct-fp16"
    )


def test_cloudflare_configuration_manquante():
    with patch.dict(os.environ, {
        "CLOUDFLARE_API_TOKEN": "",
        "CLOUDFLARE_ACCOUNT_ID": "abc123",
    }):
        with pytest.raises(ProviderNotConfigured, match="CLOUDFLARE_API_TOKEN"):
            CloudflareAdapter()._endpoint()
    with patch.dict(os.environ, {
        "CLOUDFLARE_API_TOKEN": "test-token-factice",
        "CLOUDFLARE_ACCOUNT_ID": "",
    }):
        with pytest.raises(ProviderNotConfigured, match="CLOUDFLARE_ACCOUNT_ID"):
            CloudflareAdapter()._endpoint()
    with patch.dict(os.environ, {
        "CLOUDFLARE_API_TOKEN": "test-token-factice",
        "CLOUDFLARE_ACCOUNT_ID": "abc123",
        "CLOUDFLARE_AI_MODEL": "modele-invalide",
    }):
        with pytest.raises(ProviderNotConfigured, match="CLOUDFLARE_AI_MODEL"):
            CloudflareAdapter()._endpoint()


def test_cloudflare_appel_reussi_texte_fr():
    payload = {"success": True, "result": {"response": "Bonjour ! Comment puis-je vous aider ?"}}
    with patch.dict(os.environ, CLOUDFLARE_ENV), patch(
        "ai_providers.requests.post", return_value=_response(payload=payload)
    ) as post:
        result = CloudflareAdapter().generate(["Bonjour, tu es qui ?"], want_json=False)

    assert result.text == "Bonjour ! Comment puis-je vous aider ?"
    assert result.provider == "cloudflare"
    assert result.model == "@cf/meta/llama-3.1-8b-instruct-fp16"
    request = post.call_args.kwargs
    assert request["headers"]["Authorization"] == "Bearer test-token-factice"
    assert request["json"]["messages"] == [
        {"role": "user", "content": "Bonjour, tu es qui ?"}
    ]
    assert request["timeout"] == 60


def test_cloudflare_mode_json_exige_un_system_message():
    payload = {"success": True, "result": {"response": '{"action": "respond", "reply": "Bonjour"}'}}
    with patch.dict(os.environ, CLOUDFLARE_ENV), patch(
        "ai_providers.requests.post", return_value=_response(payload=payload)
    ) as post:
        result = CloudflareAdapter().generate(["Historique : ... Message : ..."], want_json=True)

    assert result.text.startswith("{")
    messages = post.call_args.kwargs["json"]["messages"]
    assert messages[0]["role"] == "system"
    assert "JSON" in messages[0]["content"]
    assert messages[1]["role"] == "user"


def test_cloudflare_refuse_les_fichiers_non_textes():
    with patch.dict(os.environ, CLOUDFLARE_ENV):
        with pytest.raises(ProviderNotConfigured):
            CloudflareAdapter().generate(
                [{"mime_type": "image/png", "data": b"png"}], want_json=False
            )


def test_cloudflare_auth_refusee_ne_divulgue_pas_le_token():
    resp = _response(status=401, payload={"success": False, "errors": [{"code": 10000}]})
    with patch.dict(os.environ, CLOUDFLARE_ENV), patch(
        "ai_providers.requests.post", return_value=resp
    ):
        with pytest.raises(ProviderAuthError) as exc_info:
            CloudflareAdapter().generate(["Test"], want_json=False)
    assert "test-token-factice" not in str(exc_info.value)


def test_cloudflare_modele_paid_plan_403_5035():
    resp = _response(status=403, payload={"success": False, "errors": [{"code": 5035}]})
    with patch.dict(os.environ, CLOUDFLARE_ENV), patch(
        "ai_providers.requests.post", return_value=resp
    ):
        with pytest.raises(ProviderQuotaError, match="Workers Paid"):
            CloudflareAdapter().generate(["Test"], want_json=False)


def test_cloudflare_403_autre_que_5035_est_une_auth_error():
    resp = _response(status=403, payload={"success": False, "errors": [{"code": 10000}]})
    with patch.dict(os.environ, CLOUDFLARE_ENV), patch(
        "ai_providers.requests.post", return_value=resp
    ):
        with pytest.raises(ProviderAuthError):
            CloudflareAdapter().generate(["Test"], want_json=False)


def test_cloudflare_quota_depasse_429():
    resp = _response(status=429, payload={"success": False, "errors": [{"code": 10001}]})
    with patch.dict(os.environ, CLOUDFLARE_ENV), patch(
        "ai_providers.requests.post", return_value=resp
    ):
        with pytest.raises(ProviderQuotaError, match="Quota"):
            CloudflareAdapter().generate(["Test"], want_json=False)


def test_cloudflare_timeout_et_connexion():
    with patch.dict(os.environ, CLOUDFLARE_ENV), patch(
        "ai_providers.requests.post", side_effect=requests.Timeout()
    ):
        with pytest.raises(ProviderUnavailableError, match="expiré"):
            CloudflareAdapter().generate(["Test"], want_json=False)
    with patch.dict(os.environ, CLOUDFLARE_ENV), patch(
        "ai_providers.requests.post", side_effect=requests.ConnectionError()
    ):
        with pytest.raises(ProviderUnavailableError, match="injoignable"):
            CloudflareAdapter().generate(["Test"], want_json=False)


def test_cloudflare_reponse_sans_texte():
    resp = _response(payload={"success": True, "result": {}})
    with patch.dict(os.environ, CLOUDFLARE_ENV), patch(
        "ai_providers.requests.post", return_value=resp
    ):
        with pytest.raises(ValueError):
            CloudflareAdapter().generate(["Test"], want_json=False)


def test_cloudflare_opt_in_pas_de_detection_automatique():
    """Même avec les deux clés configurées, le classique reste sur Gemini."""
    env = dict(CLOUDFLARE_ENV)
    env["GEMINI_API_KEY"] = "cle-factice"
    with patch.dict(os.environ, env):
        os.environ.pop("AI_PROVIDER", None)  # variable non définie : détection auto
        assert selected_provider_names() == ["gemini"]
        config = provider_configurations()
        assert config["cloudflare"]["configured"] is True
        assert config["cloudflare"]["opt_in"] is True
        assert config["gemini"]["configured"] is True


def test_cloudflare_selection_explicite_via_ai_provider():
    with patch.dict(os.environ, {**CLOUDFLARE_ENV, "AI_PROVIDER": "cloudflare"}):
        providers = create_providers()
    assert [p.provider for p in providers] == ["cloudflare"]


def test_run_text_provider_cloudflare_routage_et_conversation_fr():
    """run_text(provider='cloudflare') appelle Uniquement Cloudflare, en français."""
    ai_services._providers = None
    payload = {"success": True, "result": {"response": "Bien sûr, voici la réponse en français."}}
    with patch.dict(os.environ, CLOUDFLARE_ENV), patch(
        "ai_providers.requests.post", return_value=_response(payload=payload)
    ) as post:
        text = ai_services.run_text(
            "Historique : [{'role': 'user', 'content': 'Bonjour'}] Message : Comment ça va ?",
            provider="cloudflare",
        )
    assert text == "Bien sûr, voici la réponse en français."
    url = post.call_args.args[0]
    assert url.startswith("https://api.cloudflare.com/client/v4/accounts/")
    assert post.call_args.kwargs["json"]["messages"][-1]["content"].startswith("Historique :")


def test_run_json_provider_cloudflare_extrait_le_json():
    ai_services._providers = None
    payload = {"success": True, "result": {"response": '{"action": "respond", "reply": "Bonjour"}'}}
    with patch.dict(os.environ, CLOUDFLARE_ENV), patch(
        "ai_providers.requests.post", return_value=_response(payload=payload)
    ):
        obj = ai_services.run_json("Produis le plan d'action", provider="cloudflare")
    assert obj == {"action": "respond", "reply": "Bonjour"}


def test_run_text_provider_cloudflare_429_devient_aiunavailable_sur():
    ai_services._providers = None
    resp = _response(status=429, payload={"success": False, "errors": []})
    with patch.dict(os.environ, CLOUDFLARE_ENV), patch(
        "ai_providers.requests.post", return_value=resp
    ):
        with pytest.raises(AIUnavailable, match="Quota"):
            ai_services.run_text("Test", provider="cloudflare")


def test_run_text_provider_cloudflare_401_message_sur_sans_secret():
    ai_services._providers = None
    resp = _response(status=401, payload={"success": False, "errors": []})
    with patch.dict(os.environ, CLOUDFLARE_ENV), patch(
        "ai_providers.requests.post", return_value=resp
    ):
        with pytest.raises(AIUnavailable) as exc_info:
            ai_services.run_text("Test", provider="cloudflare")
    assert "test-token-factice" not in str(exc_info.value)
    assert "Authentification Cloudflare" in str(exc_info.value)


def test_run_text_provider_cloudflare_500_message_genrique():
    ai_services._providers = None
    resp = _response(
        status=500,
        payload={"success": False},
        raise_exc=requests.HTTPError("500"),
    )
    with patch.dict(os.environ, CLOUDFLARE_ENV), patch(
        "ai_providers.requests.post", return_value=resp
    ):
        with pytest.raises(AIUnavailable, match="temporairement indisponible"):
            ai_services.run_text("Test", provider="cloudflare")


def test_pro_routes_agent_central_route_vers_cloudflare():
    """Les 4 appels de pro_chat passent par Cloudflare (3 principaux + 1 synthèse Laz) ;
    l'extraction de documents Pro (multimodal) reste sur la chaîne par défaut."""
    from pathlib import Path
    source = Path("pro_routes.py").read_text(encoding="utf-8")
    assert source.count("provider=PRO_AI_PROVIDER") == 4
    import ai_services
    assert ai_services.PRO_AI_PROVIDER == "cloudflare"
    assert "run_text(prompt, [(mime_type, data)])" in source  # documents inchangés


def test_defaut_sans_provider_conserve_la_chain_existante():
    """Sans provider, run_text utilise la chaîne configurée (Gemini par défaut)."""
    ai_services._providers = None
    with patch.dict(os.environ, {**CLOUDFLARE_ENV, "AI_PROVIDER": "gemini"}):
        providers = create_providers()
    assert [p.provider for p in providers] == ["gemini"]
