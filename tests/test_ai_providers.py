import base64
import os
from unittest.mock import patch

from ai_providers import (
    OpenAICompatibleAdapter,
    ProviderNotConfigured,
    create_providers,
    provider_configurations,
)


def test_openai_compatible_adapter_sends_json_and_image_without_network():
    response = type("Response", (), {
        "json": lambda self: {
            "model": "vision-test",
            "choices": [{"message": {"content": '{"ok":true}'}}],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 4,
                "total_tokens": 14,
            },
        },
        "raise_for_status": lambda self: None,
    })()
    with patch.dict(os.environ, {
        "OPENAI_COMPATIBLE_BASE_URL": "http://localhost:11434/v1",
        "OPENAI_COMPATIBLE_API_KEY": "",
        "OPENAI_COMPATIBLE_MODEL": "vision-test",
    }), patch("ai_providers.requests.post", return_value=response) as post:
        result = OpenAICompatibleAdapter().generate(
            ["Inspect this image", {"mime_type": "image/png", "data": b"png-data"}],
            want_json=True,
        )

    assert result.text == '{"ok":true}'
    assert result.provider == "openai_compatible"
    assert result.input_tokens == 10
    assert result.output_tokens == 4
    request = post.call_args.kwargs
    assert request["timeout"] == 30
    assert request["json"]["response_format"] == {"type": "json_object"}
    image = request["json"]["messages"][0]["content"][1]["image_url"]["url"]
    assert image.endswith(base64.b64encode(b"png-data").decode("ascii"))


def test_provider_chain_can_select_multiple_adapters_in_order():
    with patch.dict(os.environ, {
        "AI_PROVIDER": "openai_compatible,gemini",
        "GEMINI_API_KEY": "",
        "OPENAI_COMPATIBLE_BASE_URL": "",
        "OPENAI_COMPATIBLE_MODEL": "",
    }):
        providers = create_providers()
        config = provider_configurations()

    assert [provider.provider for provider in providers] == [
        "openai_compatible",
        "gemini",
    ]
    assert config["openai_compatible"]["configured"] is False
    assert config["gemini"]["configured"] is False


def test_openai_compatible_adapter_requires_a_valid_endpoint_and_model():
    with patch.dict(os.environ, {
        "OPENAI_COMPATIBLE_BASE_URL": "",
        "OPENAI_COMPATIBLE_MODEL": "",
    }):
        try:
            OpenAICompatibleAdapter().generate(["Test"], want_json=False)
        except ProviderNotConfigured as exc:
            assert "BASE_URL" in str(exc)
        else:
            raise AssertionError("Missing provider configuration must be explicit.")


def test_remote_openai_compatible_endpoint_requires_https_and_authentication():
    with patch("ai_providers.requests.post") as post, patch.dict(os.environ, {
        "OPENAI_COMPATIBLE_BASE_URL": "http://provider.example/v1",
        "OPENAI_COMPATIBLE_API_KEY": "",
        "OPENAI_COMPATIBLE_MODEL": "remote-test",
    }):
        try:
            OpenAICompatibleAdapter().generate(["Test"], want_json=False)
        except ProviderNotConfigured as exc:
            assert "HTTPS" in str(exc)
        else:
            raise AssertionError("Remote HTTP endpoints must be rejected.")
        with patch.dict(os.environ, {
            "OPENAI_COMPATIBLE_BASE_URL": "https://provider.example/v1",
        }):
            try:
                OpenAICompatibleAdapter().generate(["Test"], want_json=False)
            except ProviderNotConfigured as exc:
                assert "API_KEY" in str(exc)
            else:
                raise AssertionError("Remote endpoints must require authentication.")
    post.assert_not_called()
