"""Provider ports and concrete adapters for model-backed AI operations."""

import base64
from dataclasses import dataclass
import os
from typing import Mapping, Protocol, Sequence
from urllib.parse import urlparse

import requests


class ProviderNotConfigured(RuntimeError):
    """The selected provider is unsupported or lacks required configuration."""


@dataclass(frozen=True)
class ProviderResponse:
    text: str
    provider: str
    model: str
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None


class AIProvider(Protocol):
    provider: str
    model: str

    def generate(self, parts: list, want_json: bool) -> ProviderResponse:
        ...


def _token_count(metadata, attribute):
    if isinstance(metadata, Mapping):
        value = metadata.get(attribute)
    else:
        value = getattr(metadata, attribute, None) if metadata is not None else None
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


class GeminiAdapter:
    provider = "gemini"

    def __init__(self) -> None:
        self._api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        self.model = os.environ.get("GEMINI_MODEL", "gemini-3.6-flash").strip()
        self._model = None

    def _get_model(self):
        if not self._api_key:
            raise ProviderNotConfigured("GEMINI_API_KEY n'est pas configurée.")
        if not self.model:
            raise ProviderNotConfigured("GEMINI_MODEL doit être configuré.")
        if self._model is None:
            try:
                import google.generativeai as genai
            except ImportError as exc:
                raise ProviderNotConfigured("Le SDK Gemini n'est pas installé.") from exc
            genai.configure(api_key=self._api_key)
            self._model = genai.GenerativeModel(self.model)
        return self._model

    def generate(self, parts: list, want_json: bool) -> ProviderResponse:
        model = self._get_model()
        config = {"response_mime_type": "application/json"} if want_json else None
        response = (
            model.generate_content(parts, generation_config=config)
            if config
            else model.generate_content(parts)
        )
        usage = getattr(response, "usage_metadata", None)
        return ProviderResponse(
            text=(response.text or "").strip(),
            provider=self.provider,
            model=self.model,
            input_tokens=_token_count(usage, "prompt_token_count"),
            output_tokens=_token_count(usage, "candidates_token_count"),
            total_tokens=_token_count(usage, "total_token_count"),
        )


class OpenAICompatibleAdapter:
    """Adapter for OpenAI Chat Completions-compatible APIs, including local servers."""

    provider = "openai_compatible"

    def __init__(self) -> None:
        self._base_url = os.environ.get("OPENAI_COMPATIBLE_BASE_URL", "").strip().rstrip("/")
        self._api_key = os.environ.get("OPENAI_COMPATIBLE_API_KEY", "").strip()
        self.model = os.environ.get("OPENAI_COMPATIBLE_MODEL", "").strip()

    def _endpoint(self):
        parsed = urlparse(self._base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ProviderNotConfigured(
                "OPENAI_COMPATIBLE_BASE_URL doit être une URL HTTP(S) configurée."
            )
        if not self.model:
            raise ProviderNotConfigured("OPENAI_COMPATIBLE_MODEL doit être configuré.")
        is_local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if not is_local and parsed.scheme != "https":
            raise ProviderNotConfigured("Les endpoints IA non locaux doivent utiliser HTTPS.")
        if not is_local and not self._api_key:
            raise ProviderNotConfigured(
                "OPENAI_COMPATIBLE_API_KEY est requise pour un endpoint distant."
            )
        return f"{self._base_url}/chat/completions"

    @staticmethod
    def _message_content(parts):
        text_parts = []
        multimodal_parts = []
        for part in parts:
            if isinstance(part, str):
                text_parts.append(part)
                continue
            if not isinstance(part, dict):
                raise ProviderNotConfigured("Format d'entrée non pris en charge.")
            mime_type = part.get("mime_type")
            data = part.get("data")
            if not isinstance(mime_type, str) or not isinstance(data, bytes):
                raise ProviderNotConfigured("Format de fichier non pris en charge.")
            if not mime_type.startswith("image/"):
                raise ProviderNotConfigured(
                    "Cet adaptateur accepte le texte et les images, mais pas ce format de fichier."
                )
            encoded = base64.b64encode(data).decode("ascii")
            multimodal_parts.append({
                "type": "image_url",
                "image_url": {"url": f"data:{mime_type};base64,{encoded}"},
            })

        if not multimodal_parts:
            return "\n".join(text_parts)
        content = [{"type": "text", "text": text} for text in text_parts]
        return content + multimodal_parts

    def generate(self, parts: list, want_json: bool) -> ProviderResponse:
        endpoint = self._endpoint()
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": self._message_content(parts)}],
        }
        if want_json:
            payload["response_format"] = {"type": "json_object"}

        response = requests.post(endpoint, json=payload, headers=headers, timeout=30)
        response.raise_for_status()
        result = response.json()
        choices = result.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ValueError("The provider returned no choices.")
        message = choices[0].get("message", {})
        content = message.get("content")
        if isinstance(content, list):
            text = "\n".join(
                item["text"] for item in content
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            )
        elif isinstance(content, str):
            text = content
        else:
            raise ValueError("The provider response has no text content.")

        usage = result.get("usage")
        return ProviderResponse(
            text=text.strip(),
            provider=self.provider,
            model=result.get("model") or self.model,
            input_tokens=_token_count(usage, "prompt_tokens"),
            output_tokens=_token_count(usage, "completion_tokens"),
            total_tokens=_token_count(usage, "total_tokens"),
        )


_PROVIDER_FACTORIES = {
    "gemini": GeminiAdapter,
    "openai_compatible": OpenAICompatibleAdapter,
}


def selected_provider_names() -> list[str]:
    configured = os.environ.get("AI_PROVIDER")
    if configured is not None:
        return [name.strip().lower() for name in configured.split(",") if name.strip()]
    available = [
        name for name, value in provider_configurations().items()
        if value.get("configured")
    ]
    # Preserve a single explicitly configured legacy provider. If several are
    # configured, require an operator to choose an order instead of guessing.
    return available if len(available) == 1 else []


def provider_configurations() -> dict[str, dict[str, object]]:
    compatible_url = os.environ.get("OPENAI_COMPATIBLE_BASE_URL", "").strip()
    compatible_parsed = urlparse(compatible_url)
    compatible_local = compatible_parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    compatible_configured = bool(
        compatible_parsed.scheme in {"http", "https"}
        and compatible_parsed.netloc
        and os.environ.get("OPENAI_COMPATIBLE_MODEL", "").strip()
        and (
            compatible_local
            or (
                compatible_parsed.scheme == "https"
                and os.environ.get("OPENAI_COMPATIBLE_API_KEY", "").strip()
            )
        )
    )
    return {
        "gemini": {
            "configured": bool(
                os.environ.get("GEMINI_API_KEY", "").strip()
                and os.environ.get("GEMINI_MODEL", "gemini-3.6-flash").strip()
            ),
            "model": os.environ.get("GEMINI_MODEL", "gemini-3.6-flash").strip() or None,
        },
        "openai_compatible": {
            "configured": compatible_configured,
            "model": os.environ.get("OPENAI_COMPATIBLE_MODEL", "").strip() or None,
        },
    }


def create_providers(provider_names: Sequence[str] | None = None) -> tuple[AIProvider, ...]:
    selected = list(provider_names) if provider_names is not None else selected_provider_names()
    if not selected:
        raise ProviderNotConfigured("Aucun fournisseur IA n'est sélectionné.")

    providers = []
    for name in selected:
        normalized = name.strip().lower()
        factory = _PROVIDER_FACTORIES.get(normalized)
        if factory is None:
            raise ProviderNotConfigured(
                f"Le fournisseur IA configuré ({normalized or 'vide'}) n'est pas pris en charge."
            )
        providers.append(factory())
    return tuple(providers)
