"""Tests du fournisseur Scaleway Generative APIs Serverless et de son routage Pro.

Aucun appel réseau réel : requests.post est mocké. Les secrets utilisés sont
des valeurs factices ("scw-secret-factice"), jamais de vraies clés.
"""
import json
import os
import uuid
from unittest.mock import patch

import pytest
import requests

os.environ.setdefault(
    "DATABASE_URL",
    "sqlite:///file:batiswift_scaleway_tests?mode=memory&cache=shared&uri=true",
)
os.environ.setdefault("IS_TEST_MODE", "true")
os.environ.setdefault("LEAD_PAYMENTS_ENABLED", "false")
os.environ.setdefault("STRIPE_SECRET_KEY", "sk_test_scaleway_mock")

import agent
import ai_services
from ai_providers import (
    DEFAULT_SCALEWAY_BASE_URL,
    DEFAULT_SCALEWAY_MODEL,
    ProviderAuthError,
    ProviderNotConfigured,
    ProviderQuotaError,
    ProviderUnavailableError,
    ScalewayAdapter,
    create_providers,
    provider_configurations,
    selected_provider_names,
)
from ai_services import AIUnavailable
from database import Artisan, db
from pro_models import ProSubscription

SCALEWAY_ENV = {
    "SCALEWAY_API_KEY": "scw-secret-factice",
    "SCALEWAY_MODEL": DEFAULT_SCALEWAY_MODEL,
    "SCALEWAY_BASE_URL": DEFAULT_SCALEWAY_BASE_URL,
    "AI_PROVIDER": "",
    "GEMINI_API_KEY": "",
    "CLOUDFLARE_API_TOKEN": "",
    "CLOUDFLARE_ACCOUNT_ID": "",
    "OPENAI_COMPATIBLE_BASE_URL": "",
    "OPENAI_COMPATIBLE_API_KEY": "",
    "OPENAI_COMPATIBLE_MODEL": "",
}


def _response(status=200, payload=None, lines=None, raise_exc=None):
    resp = type("Response", (), {})()
    resp.status_code = status
    resp.json = lambda: payload if payload is not None else {}
    if lines is not None:
        resp.iter_lines = lambda decode_unicode=True: iter(lines)
    if raise_exc is not None:
        def _raise():
            raise raise_exc
        resp.raise_for_status = _raise
    else:
        resp.raise_for_status = lambda: None
    return resp


def test_scaleway_endpoint_et_authentification():
    with patch.dict(os.environ, SCALEWAY_ENV):
        adapter = ScalewayAdapter()
        endpoint = adapter._endpoint()
    assert endpoint == "https://api.scaleway.ai/v1/chat/completions"
    assert adapter.model == "llama-3.3-70b-instruct"


def test_scaleway_configuration_manquante_ou_invalide():
    with patch.dict(os.environ, {"SCALEWAY_API_KEY": ""}):
        with pytest.raises(ProviderNotConfigured, match="SCALEWAY_API_KEY"):
            ScalewayAdapter()._endpoint()
    with patch.dict(os.environ, {"SCALEWAY_API_KEY": "scw-secret-factice", "SCALEWAY_MODEL": ""}):
        with pytest.raises(ProviderNotConfigured, match="SCALEWAY_MODEL"):
            ScalewayAdapter()._endpoint()
    with patch.dict(os.environ, {
        "SCALEWAY_API_KEY": "scw-secret-factice",
        "SCALEWAY_BASE_URL": "http://api.scaleway.ai/v1",
    }):
        with pytest.raises(ProviderNotConfigured, match="HTTPS"):
            ScalewayAdapter()._endpoint()
    with patch.dict(os.environ, {
        "SCALEWAY_API_KEY": "scw-secret-factice",
        "SCALEWAY_TIMEOUT_SECONDS": "0",
    }):
        with pytest.raises(ProviderNotConfigured, match="SCALEWAY_TIMEOUT_SECONDS"):
            ScalewayAdapter()


def test_scaleway_appel_textuel_simple_et_tokens():
    payload = {
        "id": "cmpl-scw-1",
        "model": "llama-3.3-70b-instruct",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": "Bonjour artisan, comment puis-je aider ?"},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 18, "completion_tokens": 9, "total_tokens": 27},
    }
    with patch.dict(os.environ, SCALEWAY_ENV), patch(
        "ai_providers.requests.post", return_value=_response(payload=payload)
    ) as post:
        result = ScalewayAdapter().generate(["Bonjour, prépare mon devis."], want_json=False)

    assert result.text == "Bonjour artisan, comment puis-je aider ?"
    assert result.provider == "scaleway"
    assert result.model == "llama-3.3-70b-instruct"
    assert result.input_tokens == 18
    assert result.output_tokens == 9
    assert result.total_tokens == 27
    req = post.call_args.kwargs
    assert post.call_args.args[0] == "https://api.scaleway.ai/v1/chat/completions"
    assert req["headers"]["Authorization"] == "Bearer scw-secret-factice"
    assert req["json"]["model"] == "llama-3.3-70b-instruct"
    assert req["json"]["messages"] == [{"role": "user", "content": "Bonjour, prépare mon devis."}]
    assert req["timeout"] == 60.0


def test_scaleway_selection_modele_par_env_sans_modifier_le_code():
    payload = {
        "model": "qwen3-235b-a22b-instruct-2507",
        "choices": [{"message": {"role": "assistant", "content": "OK"}}],
        "usage": {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5},
    }
    with patch.dict(os.environ, {
        **SCALEWAY_ENV,
        "SCALEWAY_MODEL": "qwen3-235b-a22b-instruct-2507",
    }), patch("ai_providers.requests.post", return_value=_response(payload=payload)) as post:
        result = ScalewayAdapter().generate(["Test"], want_json=False)

    assert result.model == "qwen3-235b-a22b-instruct-2507"
    assert post.call_args.kwargs["json"]["model"] == "qwen3-235b-a22b-instruct-2507"


def test_scaleway_conversation_avec_historique():
    history = [
        {"role": "system", "content": "Tu es l'agent BâtiSwift Pro."},
        {"role": "user", "content": "Quel est le suivi du chantier Lyon ?"},
        {"role": "assistant", "content": "Le lot plomberie est en cours."},
        {"role": "user", "content": "Prépare une tâche de relance client."},
    ]
    payload = {
        "model": DEFAULT_SCALEWAY_MODEL,
        "choices": [{"message": {"role": "assistant", "content": "Tâche prête à confirmer."}}],
        "usage": {"prompt_tokens": 42, "completion_tokens": 6, "total_tokens": 48},
    }
    with patch.dict(os.environ, SCALEWAY_ENV), patch(
        "ai_providers.requests.post", return_value=_response(payload=payload)
    ) as post:
        res = ai_services.run_chat(history, provider="scaleway")

    assert res["content"] == "Tâche prête à confirmer."
    assert res["provider"] == "scaleway"
    assert res["usage"] == {"input_tokens": 42, "output_tokens": 6, "total_tokens": 48}
    assert post.call_args.kwargs["json"]["messages"] == history


def test_scaleway_function_calling_et_retour_resultat_outil():
    tools = [{
        "type": "function",
        "function": {
            "name": "laz_list_projects",
            "description": "Liste les chantiers autorisés dans BâtiSwift Laz.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    }]
    turn1_payload = {
        "model": DEFAULT_SCALEWAY_MODEL,
        "choices": [{
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call_laz_1",
                    "type": "function",
                    "function": {"name": "laz_list_projects", "arguments": "{}"},
                }],
            },
            "finish_reason": "tool_calls",
        }],
        "usage": {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42},
    }
    turn2_payload = {
        "model": DEFAULT_SCALEWAY_MODEL,
        "choices": [{
            "message": {
                "role": "assistant",
                "content": "Vous avez 1 chantier actif : Rénovation Dupont.",
            },
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 55, "completion_tokens": 14, "total_tokens": 69},
    }

    messages = [{"role": "user", "content": "Liste mes chantiers Laz."}]
    with patch.dict(os.environ, SCALEWAY_ENV), patch(
        "ai_providers.requests.post",
        side_effect=[_response(payload=turn1_payload), _response(payload=turn2_payload)],
    ) as post:
        step1 = ai_services.run_chat(messages, tools=tools, tool_choice="auto", provider="scaleway")
        assert step1["tool_calls"] == [{
            "id": "call_laz_1",
            "type": "function",
            "function": {"name": "laz_list_projects", "arguments": "{}"},
        }]

        # Conservation des appels d'outils + retour du résultat d'outil au modèle
        messages.append({
            "role": "assistant",
            "content": step1["content"] or None,
            "tool_calls": step1["tool_calls"],
        })
        messages.append({
            "role": "tool",
            "tool_call_id": "call_laz_1",
            "name": "laz_list_projects",
            "content": json.dumps([{"id": "proj_1", "name": "Rénovation Dupont"}]),
        })
        step2 = ai_services.run_chat(messages, tools=tools, provider="scaleway")

    assert step2["content"] == "Vous avez 1 chantier actif : Rénovation Dupont."
    assert step2["tool_calls"] == []
    assert post.call_args_list[0].kwargs["json"]["tools"] == tools
    assert post.call_args_list[0].kwargs["json"]["tool_choice"] == "auto"
    sent_turn2 = post.call_args_list[1].kwargs["json"]["messages"]
    assert sent_turn2[1]["tool_calls"][0]["id"] == "call_laz_1"
    assert sent_turn2[2]["role"] == "tool"
    assert sent_turn2[2]["tool_call_id"] == "call_laz_1"


def test_scaleway_streaming_sse_et_tool_calls():
    sse_lines = [
        'data: {"model":"llama-3.3-70b-instruct","choices":[{"delta":{"content":"Bonjour "}}]}',
        'data: {"choices":[{"delta":{"content":"artisan."}}]}',
        'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":3,"total_tokens":13}}',
        "data: [DONE]",
    ]
    with patch.dict(os.environ, SCALEWAY_ENV), patch(
        "ai_providers.requests.post", return_value=_response(lines=sse_lines)
    ) as post:
        res = ai_services.run_chat(
            [{"role": "user", "content": "Bonjour"}],
            stream=True,
            provider="scaleway",
        )
    assert res["content"] == "Bonjour artisan."
    assert res["usage"] == {"input_tokens": 10, "output_tokens": 3, "total_tokens": 13}
    assert post.call_args.kwargs["stream"] is True
    assert post.call_args.kwargs["json"]["stream"] is True


def test_scaleway_erreurs_api_et_timeout_sans_fuite_de_cle():
    ai_services._providers = None
    with patch.dict(os.environ, SCALEWAY_ENV):
        with patch(
            "ai_providers.requests.post",
            return_value=_response(status=401, payload={"error": "invalid_api_key"}),
        ):
            with pytest.raises(ProviderAuthError) as auth_exc:
                ScalewayAdapter().generate(["Test"], want_json=False)
            assert "scw-secret-factice" not in str(auth_exc.value)

        with patch(
            "ai_providers.requests.post",
            return_value=_response(status=401, payload={"error": "invalid_api_key"}),
        ):
            with pytest.raises(AIUnavailable, match="Authentification Scaleway"):
                ai_services.run_text("Test", provider="scaleway")

        with patch(
            "ai_providers.requests.post",
            return_value=_response(status=429, payload={"error": "rate_limit"}),
        ):
            with pytest.raises(ProviderQuotaError, match="Quota Scaleway"):
                ScalewayAdapter().generate(["Test"], want_json=False)

        with patch(
            "ai_providers.requests.post",
            return_value=_response(status=503, payload={"error": "overloaded"}),
        ):
            with pytest.raises(ProviderUnavailableError, match="indisponible"):
                ScalewayAdapter().generate(["Test"], want_json=False)

        with patch("ai_providers.requests.post", side_effect=requests.Timeout()):
            with pytest.raises(ProviderUnavailableError, match="expiré"):
                ScalewayAdapter().generate(["Test"], want_json=False)

        with patch("ai_providers.requests.post", side_effect=requests.Timeout()):
            with pytest.raises(AIUnavailable, match="expiré"):
                ai_services.run_text("Test", provider="scaleway")

        with patch(
            "ai_providers.requests.post",
            return_value=_response(payload={"choices": []}),
        ):
            with pytest.raises(AIUnavailable):
                ai_services.run_text("Test", provider="scaleway")


def test_scaleway_opt_in_conserve_gemini_pour_multimodal_et_defaut():
    env = dict(SCALEWAY_ENV)
    env["GEMINI_API_KEY"] = "gemini-factice"
    with patch.dict(os.environ, env):
        os.environ.pop("AI_PROVIDER", None)
        assert selected_provider_names() == ["gemini"]
        config = provider_configurations()
        assert config["scaleway"]["configured"] is True
        assert config["scaleway"]["opt_in"] is True
        assert config["gemini"]["configured"] is True
        assert ai_services.PRO_AI_PROVIDER == "scaleway"
        assert ai_services.PRO_MULTIMODAL_AI_PROVIDER is None
        with pytest.raises(ProviderNotConfigured, match="Gemini"):
            ScalewayAdapter().generate(
                [{"mime_type": "application/pdf", "data": b"%PDF-1.4"}],
                want_json=False,
            )


def test_scaleway_compatibilite_route_pro_chat_flask():
    with agent.app.app_context():
        db.create_all()
        artisan = Artisan(
            nom="Artisan Scaleway",
            email=f"{uuid.uuid4()}@example.test",
            password_hash="synthetic-test-hash",
            telephone="0600000000",
            ville="Lyon",
            latitude=45.7640,
            longitude=4.8357,
            rayon=30,
            role="artisan",
            confirmed=True,
            plan="pro",
            subscription_active=True,
        )
        db.session.add(artisan)
        db.session.commit()
        db.session.add(ProSubscription(
            artisan_id=artisan.id,
            stripe_checkout_session_id=f"cs_scw_{artisan.id}",
            stripe_subscription_id=f"sub_scw_{artisan.id}",
            status="active",
        ))
        db.session.commit()
        headers = {"Authorization": "Bearer " + agent.create_token(artisan.id)}

    payload = {
        "model": DEFAULT_SCALEWAY_MODEL,
        "choices": [{
            "message": {
                "role": "assistant",
                "content": json.dumps({
                    "action": "respond",
                    "reply": "Bonjour, votre espace BâtiSwift Pro est opérationnel avec Scaleway.",
                    "recommendations": [],
                }),
            }
        }],
        "usage": {"prompt_tokens": 100, "completion_tokens": 18, "total_tokens": 118},
    }
    client = agent.app.test_client()
    with patch.dict(os.environ, SCALEWAY_ENV), patch(
        "ai_providers.requests.post", return_value=_response(payload=payload)
    ) as post:
        resp = client.post(
            "/api/pro/v1/chat",
            headers=headers,
            json={"message": "Bonjour Pro"},
        )

    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()
    assert data["action"] == "respond"
    assert "Scaleway" in data["reply"]
    assert post.call_args.args[0] == "https://api.scaleway.ai/v1/chat/completions"
    assert [p.provider for p in create_providers(["scaleway"])] == ["scaleway"]
