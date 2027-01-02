"""Provider ports and concrete adapters for model-backed AI operations."""

import base64
from dataclasses import dataclass
import json
import os
import re
from typing import Any, Mapping, Protocol, Sequence
from urllib.parse import urlparse

import requests


class ProviderNotConfigured(RuntimeError):
    """The selected provider is unsupported or lacks required configuration."""


class ProviderAuthError(RuntimeError):
    """The provider refused authentication (message safe to display, no secret)."""


class ProviderQuotaError(RuntimeError):
    """The provider quota is exceeded or the model requires a paid plan."""


class ProviderUnavailableError(RuntimeError):
    """The provider is unreachable or timed out."""


@dataclass(frozen=True)
class ProviderResponse:
    text: str
    provider: str
    model: str
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    tool_calls: tuple[dict[str, Any], ...] = ()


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


DEFAULT_CLOUDFLARE_AI_MODEL = "@cf/meta/llama-3.1-8b-instruct-fp16"
DEFAULT_SCALEWAY_BASE_URL = "https://api.scaleway.ai/v1"
DEFAULT_SCALEWAY_MODEL = "llama-3.3-70b-instruct"
DEFAULT_SCALEWAY_TIMEOUT_SECONDS = 60.0


class ScalewayAdapter:
    """Adapter for Scaleway Generative APIs (Serverless, OpenAI-compatible).

    Endpoint : POST https://api.scaleway.ai/v1/chat/completions
    Auth     : Authorization: Bearer {SCALEWAY_API_KEY}
    Supports : text chat, JSON mode, OpenAI-compatible tool/function calling,
               multi-turn conversation history, usage accounting, and streaming.
    Opt-in   : utilisé explicitement par BâtiSwift Pro (PRO_AI_PROVIDER=scaleway)
               ou via AI_PROVIDER, sans remplacer Gemini pour le multimodal.
    """

    provider = "scaleway"

    def __init__(self) -> None:
        self._api_key = os.environ.get("SCALEWAY_API_KEY", "").strip()
        raw_base = os.environ.get("SCALEWAY_BASE_URL", DEFAULT_SCALEWAY_BASE_URL).strip()
        self._base_url = (raw_base or DEFAULT_SCALEWAY_BASE_URL).rstrip("/")
        env_model = os.environ.get("SCALEWAY_MODEL")
        self.model = (
            DEFAULT_SCALEWAY_MODEL if env_model is None else env_model.strip()
        )
        raw_timeout = os.environ.get("SCALEWAY_TIMEOUT_SECONDS", "").strip()
        if raw_timeout:
            try:
                timeout = float(raw_timeout)
            except ValueError as exc:
                raise ProviderNotConfigured("SCALEWAY_TIMEOUT_SECONDS invalide.") from exc
            if timeout <= 0:
                raise ProviderNotConfigured("SCALEWAY_TIMEOUT_SECONDS doit être positif.")
            self._timeout = timeout
        else:
            self._timeout = DEFAULT_SCALEWAY_TIMEOUT_SECONDS

    def _endpoint(self) -> str:
        if not self._api_key:
            raise ProviderNotConfigured("SCALEWAY_API_KEY n'est pas configurée.")
        if not self.model:
            raise ProviderNotConfigured("SCALEWAY_MODEL doit être configuré.")
        parsed = urlparse(self._base_url)
        is_local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        valid_scheme = parsed.scheme in {"http", "https"} if is_local else parsed.scheme == "https"
        if not valid_scheme or not parsed.netloc:
            raise ProviderNotConfigured("SCALEWAY_BASE_URL doit être une URL HTTPS valide.")
        return f"{self._base_url}/chat/completions"

    @staticmethod
    def _text_content(parts: list) -> str:
        text_parts = []
        for part in parts:
            if isinstance(part, str):
                text_parts.append(part)
                continue
            raise ProviderNotConfigured(
                "Le fournisseur texte Scaleway n'accepte que du texte ; les fichiers "
                "(photos, PDF, audio) restent analysés par Gemini."
            )
        return "\n".join(text_parts)

    @staticmethod
    def _normalize_messages(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes)) or not messages:
            raise ValueError("L'historique des messages Scaleway ne peut pas être vide.")
        normalized: list[dict[str, Any]] = []
        for msg in messages:
            if not isinstance(msg, Mapping):
                raise ValueError("Chaque message doit être un dictionnaire.")
            role = msg.get("role")
            if role not in {"system", "user", "assistant", "tool"}:
                raise ValueError(f"Rôle de message non pris en charge : {role!r}.")
            entry: dict[str, Any] = {"role": role}
            content = msg.get("content")
            if isinstance(content, list):
                raise ProviderNotConfigured(
                    "Le fournisseur texte Scaleway n'accepte que du texte ; les fichiers "
                    "(photos, PDF, audio) restent analysés par Gemini."
                )
            if content is not None:
                entry["content"] = str(content)
            elif role != "assistant":
                entry["content"] = ""
            if role == "assistant" and msg.get("tool_calls"):
                entry["tool_calls"] = [dict(tc) for tc in msg["tool_calls"]]
                if "content" not in entry:
                    entry["content"] = None
            if role == "tool":
                if not msg.get("tool_call_id"):
                    raise ValueError("Un message 'tool' doit préciser tool_call_id.")
                entry["tool_call_id"] = str(msg["tool_call_id"])
                if msg.get("name"):
                    entry["name"] = str(msg["name"])
            normalized.append(entry)
        return normalized

    @staticmethod
    def _normalize_tool_calls(raw_tool_calls: Any) -> tuple[dict[str, Any], ...]:
        if not isinstance(raw_tool_calls, list):
            return ()
        calls: list[dict[str, Any]] = []
        for item in raw_tool_calls:
            if not isinstance(item, Mapping):
                continue
            fn = item.get("function")
            if not isinstance(fn, Mapping):
                continue
            name = fn.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            arguments = fn.get("arguments", "")
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments, ensure_ascii=False)
            calls.append({
                "id": str(item.get("id") or ""),
                "type": str(item.get("type") or "function"),
                "function": {
                    "name": name.strip(),
                    "arguments": arguments,
                },
            })
        return tuple(calls)

    def _parse_stream_response(self, response: requests.Response) -> ProviderResponse:
        text_chunks: list[str] = []
        tool_buffers: dict[int, dict[str, Any]] = {}
        model_name = self.model
        usage: Any = None

        for raw_line in response.iter_lines(decode_unicode=True):
            if not raw_line:
                continue
            line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, bytes) else str(raw_line)
            line = line.strip()
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
            except ValueError as exc:
                raise ValueError("Flux Scaleway invalide (JSON corrompu).") from exc
            if isinstance(chunk.get("model"), str) and chunk["model"].strip():
                model_name = chunk["model"].strip()
            if chunk.get("usage") is not None:
                usage = chunk.get("usage")
            choices = chunk.get("choices")
            if not isinstance(choices, list) or not choices:
                continue
            delta = choices[0].get("delta") or {}
            if isinstance(delta.get("content"), str):
                text_chunks.append(delta["content"])
            delta_tools = delta.get("tool_calls")
            if isinstance(delta_tools, list):
                for tc in delta_tools:
                    if not isinstance(tc, Mapping):
                        continue
                    idx = tc.get("index", 0)
                    buf = tool_buffers.setdefault(idx, {
                        "id": "",
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    })
                    if tc.get("id"):
                        buf["id"] = str(tc["id"])
                    if tc.get("type"):
                        buf["type"] = str(tc["type"])
                    fn = tc.get("function") or {}
                    if isinstance(fn.get("name"), str):
                        buf["function"]["name"] += fn["name"]
                    if isinstance(fn.get("arguments"), str):
                        buf["function"]["arguments"] += fn["arguments"]

        text = "".join(text_chunks).strip()
        ordered_tools = [tool_buffers[i] for i in sorted(tool_buffers)]
        tool_calls = self._normalize_tool_calls(ordered_tools)
        if not text and not tool_calls:
            raise ValueError("La réponse Scaleway ne contient ni texte ni appel d'outil.")
        return ProviderResponse(
            text=text,
            provider=self.provider,
            model=model_name,
            input_tokens=_token_count(usage, "prompt_tokens"),
            output_tokens=_token_count(usage, "completion_tokens"),
            total_tokens=_token_count(usage, "total_tokens"),
            tool_calls=tool_calls,
        )

    def generate_chat(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        want_json: bool = False,
        tools: Sequence[Mapping[str, Any]] | None = None,
        tool_choice: str | Mapping[str, Any] | None = None,
        stream: bool = False,
    ) -> ProviderResponse:
        endpoint = self._endpoint()
        normalized_messages = self._normalize_messages(messages)
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": normalized_messages,
        }
        if tools:
            payload["tools"] = [dict(tool) for tool in tools]
            payload["tool_choice"] = tool_choice if tool_choice is not None else "auto"
        elif want_json:
            payload["response_format"] = {"type": "json_object"}
        if stream:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}

        try:
            response = requests.post(
                endpoint,
                json=payload,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                },
                timeout=self._timeout,
                stream=stream,
            )
        except requests.Timeout as exc:
            raise ProviderUnavailableError(
                "Scaleway Generative APIs a expiré (délai d'attente dépassé)."
            ) from exc
        except requests.RequestException as exc:
            raise ProviderUnavailableError(
                "Scaleway Generative APIs est injoignable."
            ) from exc

        if response.status_code in (401, 403):
            raise ProviderAuthError(
                "Authentification Scaleway refusée : vérifiez SCALEWAY_API_KEY."
            )
        if response.status_code == 429:
            raise ProviderQuotaError(
                "Quota Scaleway Generative APIs atteint. Réessayez plus tard."
            )
        if 500 <= response.status_code < 600:
            raise ProviderUnavailableError(
                "Scaleway Generative APIs est temporairement indisponible."
            )
        response.raise_for_status()

        if stream:
            return self._parse_stream_response(response)

        try:
            result = response.json()
        except ValueError as exc:
            raise ValueError("Réponse Scaleway invalide (JSON attendu).") from exc

        choices = result.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ValueError("La réponse Scaleway ne contient aucun choix.")
        message = choices[0].get("message")
        if not isinstance(message, Mapping):
            raise ValueError("La réponse Scaleway ne contient aucun message.")

        raw_content = message.get("content")
        if isinstance(raw_content, list):
            text = "\n".join(
                item["text"] for item in raw_content
                if isinstance(item, Mapping) and isinstance(item.get("text"), str)
            ).strip()
        elif isinstance(raw_content, str):
            text = raw_content.strip()
        else:
            text = ""

        tool_calls = self._normalize_tool_calls(message.get("tool_calls"))
        if not text and not tool_calls:
            raise ValueError("La réponse Scaleway ne contient ni texte ni appel d'outil.")

        usage = result.get("usage")
        return ProviderResponse(
            text=text,
            provider=self.provider,
            model=result.get("model") or self.model,
            input_tokens=_token_count(usage, "prompt_tokens"),
            output_tokens=_token_count(usage, "completion_tokens"),
            total_tokens=_token_count(usage, "total_tokens"),
            tool_calls=tool_calls,
        )

    def generate(self, parts: list, want_json: bool) -> ProviderResponse:
        messages: list[dict[str, Any]] = []
        if want_json:
            messages.append({
                "role": "system",
                "content": (
                    "Réponds UNIQUEMENT par un objet JSON valide, sans aucun texte "
                    "avant ou après l'objet."
                ),
            })
        messages.append({"role": "user", "content": self._text_content(parts)})
        return self.generate_chat(messages, want_json=want_json)


class CloudflareAdapter:
    """Adapter for the official Cloudflare Workers AI REST API.

    Endpoint : POST https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/ai/run/{MODEL}
    Auth     : Authorization: Bearer {CLOUDFLARE_API_TOKEN}
    Free plan: 10 000 Neurons/jour ; certains modèles exigent le plan Workers Paid
    (HTTP 403, code interne 5035) — géré sans jamais exposer de secret.
    Ce fournisseur est opt-in : il n'est sélectionné que explicitement
    (appels Pro ou variable AI_PROVIDER), jamais par détection automatique.
    """

    provider = "cloudflare"

    def __init__(self) -> None:
        self._api_token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
        self._account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
        self.model = os.environ.get(
            "CLOUDFLARE_AI_MODEL", DEFAULT_CLOUDFLARE_AI_MODEL
        ).strip()

    def _endpoint(self) -> str:
        if not self._api_token:
            raise ProviderNotConfigured("CLOUDFLARE_API_TOKEN n'est pas configurée.")
        if not self._account_id or not re.fullmatch(r"[A-Za-z0-9]+", self._account_id):
            raise ProviderNotConfigured(
                "CLOUDFLARE_ACCOUNT_ID n'est pas configuré ou est invalide."
            )
        if not self.model.startswith("@cf/"):
            raise ProviderNotConfigured(
                "CLOUDFLARE_AI_MODEL doit désigner un modèle Workers AI (@cf/...)."
            )
        return (
            "https://api.cloudflare.com/client/v4/accounts/"
            f"{self._account_id}/ai/run/{self.model}"
        )

    @staticmethod
    def _text_content(parts: list) -> str:
        text_parts = []
        for part in parts:
            if isinstance(part, str):
                text_parts.append(part)
                continue
            raise ProviderNotConfigured(
                "Le modèle texte Cloudflare n'accepte que du texte ; les fichiers "
                "(photos, PDF, audio) restent analysés par le fournisseur par défaut."
            )
        return "\n".join(text_parts)

    def generate(self, parts: list, want_json: bool) -> ProviderResponse:
        endpoint = self._endpoint()
        messages = []
        if want_json:
            messages.append({
                "role": "system",
                "content": (
                    "Réponds UNIQUEMENT par un objet JSON valide, sans aucun texte "
                    "avant ou après l'objet."
                ),
            })
        messages.append({"role": "user", "content": self._text_content(parts)})
        try:
            response = requests.post(
                endpoint,
                json={"messages": messages},
                headers={
                    "Authorization": f"Bearer {self._api_token}",
                    "Content-Type": "application/json",
                },
                timeout=60,
            )
        except requests.Timeout as exc:
            raise ProviderUnavailableError(
                "Cloudflare Workers AI a expiré (délai d'attente dépassé)."
            ) from exc
        except requests.RequestException as exc:
            raise ProviderUnavailableError(
                "Cloudflare Workers AI est injoignable."
            ) from exc

        if response.status_code in (401, 403):
            code = None
            try:
                errors = response.json().get("errors") or []
                if errors and isinstance(errors[0], dict):
                    code = errors[0].get("code")
            except ValueError:
                code = None
            if code == 5035:
                raise ProviderQuotaError(
                    "Le modèle Cloudflare configuré exige le plan Workers Paid. "
                    "Configurez CLOUDFLARE_AI_MODEL avec un modèle disponible sur le "
                    "forfait gratuit."
                )
            raise ProviderAuthError(
                "Authentification Cloudflare refusée : vérifiez CLOUDFLARE_API_TOKEN "
                "et la permission Workers AI du token."
            )
        if response.status_code == 429:
            raise ProviderQuotaError(
                "Quota Cloudflare Workers AI atteint (Neurons quotidiens ou débit). "
                "Réessayez plus tard."
            )
        response.raise_for_status()
        payload = response.json()
        if payload.get("success") is False:
            raise ProviderUnavailableError(
                "Cloudflare Workers AI a renvoyé une erreur inattendue."
            )
        result = payload.get("result")
        text = result.get("response") if isinstance(result, dict) else None
        if not isinstance(text, str) or not text.strip():
            raise ValueError("La réponse Cloudflare ne contient pas de texte.")
        return ProviderResponse(
            text=text.strip(),
            provider=self.provider,
            model=self.model,
            input_tokens=None,
            output_tokens=None,
            total_tokens=None,
        )


_PROVIDER_FACTORIES = {
    "gemini": GeminiAdapter,
    "openai_compatible": OpenAICompatibleAdapter,
    "cloudflare": CloudflareAdapter,
    "scaleway": ScalewayAdapter,
}


def selected_provider_names() -> list[str]:
    configured = os.environ.get("AI_PROVIDER")
    if configured is not None:
        return [name.strip().lower() for name in configured.split(",") if name.strip()]
    available = [
        name for name, value in provider_configurations().items()
        if value.get("configured") and not value.get("opt_in")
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
        # Opt-in : jamais sélectionné par détection automatique, uniquement via
        # AI_PROVIDER ou un appel explicite (agent Pro). Évite de modifier le
        # comportement du classique quand plusieurs fournisseurs sont configurés.
        "scaleway": {
            "configured": bool(os.environ.get("SCALEWAY_API_KEY", "").strip()),
            "model": (
                (os.environ.get("SCALEWAY_MODEL") or DEFAULT_SCALEWAY_MODEL).strip()
                or None
            ),
            "base_url": (
                os.environ.get("SCALEWAY_BASE_URL", DEFAULT_SCALEWAY_BASE_URL).strip()
                or DEFAULT_SCALEWAY_BASE_URL
            ).rstrip("/"),
            "opt_in": True,
        },
        "cloudflare": {
            "configured": bool(
                os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
                and os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
            ),
            "model": os.environ.get(
                "CLOUDFLARE_AI_MODEL", DEFAULT_CLOUDFLARE_AI_MODEL
            ).strip() or None,
            "opt_in": True,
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
