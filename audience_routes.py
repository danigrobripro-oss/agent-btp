"""Endpoint de mesure d'audience anonymisée (RGPD Sprint 01).

Ce module est enregistré sur le backend Marketplace (``agent-btp``) car le
frontend BâtiSwift est déployé comme site statique sur Render.

Limite architecturale importante : le consentement est actuellement stocké dans
``localStorage`` côté navigateur et n'est pas vérifiable de manière fiable par
ce serveur. Un champ ``consent=true`` dans le JSON, ainsi que les en-têtes
``Origin`` ou ``Referer``, ne sont jamais traités comme une preuve de
consentement. Une vérification serveur fiable nécessiterait un parcours de
consentement dédié côté serveur.
"""

import json
import math
import threading
import time

from flask import jsonify, request

AUDIENCE_RATE_LIMIT = "30 per minute"
AUDIENCE_MAX_BODY_BYTES = 16384          # 16 Kio par requête
AUDIENCE_MAX_EVENTS = 20                 # 20 événements par lot
AUDIENCE_RETENTION_SECONDS = 300         # compteurs agrégés conservés 5 minutes maximum

AUDIENCE_PATHS = {
    "/", "/index.html", "/404.html", "/achats.html", "/aide.html",
    "/artisan.html", "/artisan-public.html", "/carte.html", "/carte-client.html",
    "/cgu.html", "/cgv.html", "/client.html", "/client-dashboard.html",
    "/connexion.html", "/dashboard.html", "/forgot-password.html",
    "/inscription.html", "/leads.html", "/marketplace.html", "/mentions-legales.html",
    "/parametres.html", "/politique-confidentialite.html", "/profil.html",
    "/reset-password.html", "/stripe.html", "/tarifs.html", "/vitrine.html",
    "/app-ai/index.html", "/app-ai/modules/achats.html",
    "/app-ai/modules/chantier.html", "/app-ai/modules/coordination.html",
    "/app-ai/modules/qualification.html", "/app-ai/modules/travaux-sup.html",
}
AUDIENCE_EVENT_NAMES = {"click_cta", "outbound_click"}

_audience_counters = {}
_audience_window_started = time.time()
_audience_lock = threading.Lock()


def cleanup_audience(now=None):
    """Purge les compteurs agrégés expirés sans attendre une nouvelle requête."""
    global _audience_window_started
    if now is None:
        now = time.time()
    with _audience_lock:
        if now - _audience_window_started >= AUDIENCE_RETENTION_SECONDS:
            _audience_counters.clear()
            _audience_window_started = now


def get_audience_counters_snapshot():
    """Retourne une copie des compteurs anonymes courants (pour tests/diagnostic)."""
    cleanup_audience()
    with _audience_lock:
        return dict(_audience_counters)


def _audience_error(message, status_code):
    return jsonify({"error": message}), status_code


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Clé JSON dupliquée")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError("Constante JSON non finie")


def _is_finite_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _validate_event(event):
    if not isinstance(event, dict):
        return None
    event_type = event.get("t")
    if event_type == "pageview":
        required = {"t", "ts"}
        allowed = {"t", "p", "ts"}
    elif event_type == "event":
        required = {"t", "en", "ts"}
        allowed = {"t", "en", "ts"}
    elif event_type == "session":
        required = {"t", "d", "ts"}
        allowed = {"t", "p", "d", "ts"}
    else:
        return None

    if not required.issubset(event) or set(event) - allowed:
        return None
    if not _is_finite_number(event.get("ts")) or event["ts"] <= 0:
        return None
    if "p" in event and (
        not isinstance(event["p"], str) or event["p"] not in AUDIENCE_PATHS
    ):
        return None
    if event_type == "event" and event.get("en") not in AUDIENCE_EVENT_NAMES:
        return None
    if event_type == "session":
        duration = event.get("d")
        if not _is_finite_number(duration) or duration < 0 or duration > 86400000:
            return None

    clean = {"t": event_type, "ts": event["ts"]}
    if event_type == "event":
        clean["en"] = event["en"]
    return clean


def _record_audience(events, now):
    global _audience_window_started
    with _audience_lock:
        if now - _audience_window_started >= AUDIENCE_RETENTION_SECONDS:
            _audience_counters.clear()
            _audience_window_started = now
        for event in events:
            key = event["en"] if event["t"] == "event" else event["t"]
            _audience_counters[key] = _audience_counters.get(key, 0) + 1


def register_audience_routes(app, limiter):
    """Enregistre ``POST /api/audience`` en réutilisant le limiter existant.

    Aucun ``ProxyFix`` n'est activé ici : la résolution IP reste celle de
    ``flask_limiter.util.get_remote_address`` (``request.remote_addr``) afin de
    ne jamais faire confiance aux en-têtes ``X-Forwarded-For`` / ``X-Real-IP``
    fournis par le visiteur tant que le nombre exact de proxies Render n'a pas
    été vérifié en production.
    """

    @app.route("/api/audience", methods=["POST"])
    @limiter.limit(AUDIENCE_RATE_LIMIT)
    def audience():
        if not request.is_json:
            return _audience_error("Content-Type JSON requis.", 415)
        if request.content_length is not None and request.content_length > AUDIENCE_MAX_BODY_BYTES:
            return _audience_error("Requête trop volumineuse.", 413)

        raw = request.get_data(cache=True)
        if len(raw) > AUDIENCE_MAX_BODY_BYTES:
            return _audience_error("Requête trop volumineuse.", 413)
        try:
            body = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=_unique_object,
                parse_constant=_invalid_constant,
            )
        except (UnicodeDecodeError, ValueError):
            return _audience_error("JSON invalide.", 400)

        if not isinstance(body, dict) or set(body) != {"events", "ts"}:
            return _audience_error("Structure de requête invalide.", 400)
        events = body["events"]
        if not isinstance(events, list) or len(events) > AUDIENCE_MAX_EVENTS:
            return _audience_error("Lot d’événements invalide.", 400)
        if not _is_finite_number(body["ts"]) or body["ts"] <= 0:
            return _audience_error("Timestamp invalide.", 400)

        clean_events = []
        for event in events:
            clean = _validate_event(event)
            if clean is None:
                return _audience_error("Événement invalide ou champ non autorisé.", 400)
            clean_events.append(clean)

        _record_audience(clean_events, time.time())
        return jsonify({"ok": True, "received": len(clean_events)}), 200
