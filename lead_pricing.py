"""
BâtiSwift — lead_pricing.py
Moteur déterministe, configurable et testable de classification des projets
et de tarification des leads sur 4 niveaux (5 €, 10 €, 30 €, 50 €),
avec séparation stricte entre catégorie commerciale et qualité du lead.

Conçu pour le BTP avec extensibilité vers l'Énergie et l'Industrie.

Règles structurelles :
  - Le prix est TOUJOURS calculé côté serveur, de façon déterministe.
  - L'IA peut extraire des caractéristiques, mais ne décide jamais du prix.
  - Aucun tarif à 100 € : les projets de construction complète sont
    plafonnés au niveau « gros_projet » (50 €) et signalés pour revue.
  - La qualité/complétude est évaluée séparément du prix.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

# ============================================================
# GRILLE TARIFAIRE OFFICIELLE (CONFIGURABLE) — 4 NIVEAUX VALIDÉS
# ============================================================
LEAD_CATEGORIES: dict[str, dict[str, Any]] = {
    "depannage": {
        "code": "depannage",
        "label": "Petite intervention / dépannage",
        "price_cents": 500,
        "price_eur": 5,
        "description": "Dépannage ponctuel, urgence simple ou petite réparation rapide.",
    },
    "intermediaire": {
        "code": "intermediaire",
        "label": "Intervention intermédiaire",
        "price_cents": 1000,
        "price_eur": 10,
        "description": "Remplacement d'équipement simple ou intervention technique ciblée.",
    },
    "projet_moyen": {
        "code": "projet_moyen",
        "label": "Projet moyen",
        "price_cents": 3000,
        "price_eur": 30,
        "description": "Rénovation partielle, installation complète d'équipement ou lot unique sur construction neuve.",
    },
    "gros_projet": {
        "code": "gros_projet",
        "label": "Gros projet / gros chantier",
        "price_cents": 5000,
        "price_eur": 50,
        "description": "Rénovation complète, extension, gros œuvre ou chantier multi-lots d'envergure.",
    },
}

VALID_CATEGORY_CODES = tuple(LEAD_CATEGORIES.keys())
SUPPORTED_SECTORS = ("btp", "energie", "industrie")

VALID_BUILDING_TYPES = {
    "maison_individuelle",
    "immeuble",
    "batiment_commercial",
    "batiment_industriel",
    "batiment_tertiaire",
    "batiment_agricole",
}

ADVANCED_PROJECT_STAGES = {
    "terrain_identifie",
    "permis_de_construire",
    "financement",
    "preparation_chantier",
    "demarrage_imminent",
}

ALL_PROJECT_STAGES = ADVANCED_PROJECT_STAGES | {"reflexion"}

_FALSY_STRINGS = {"false", "0", "no", "non", "off", "none", "null", ""}


def _norm(text: Any) -> str:
    raw = str(text or "").strip().lower()
    normalized = unicodedata.normalize("NFKD", raw)
    return "".join(c for c in normalized if not unicodedata.combining(c))


def _to_bool(value: Any) -> bool:
    """Normalise un booléen pouvant venir d'une réponse IA en texte.

    Attention : bool("false") vaut True en Python. Les réponses IA sont
    donc converties explicitement ici.
    """
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return _norm(value) not in _FALSY_STRINGS


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    match = re.search(r"\d+", str(value).replace(" ", ""))
    return int(match.group(0)) if match else None


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = str(value).replace(" ", "").replace(",", ".")
    match = re.search(r"\d+(?:\.\d+)?", cleaned)
    return float(match.group(0)) if match else None


def _detect_sector(type_travaux: str, text_blob: str, explicit_sector: str | None) -> str:
    s = _norm(explicit_sector)
    if s in SUPPORTED_SECTORS:
        return s
    if any(k in text_blob for k in ("photovoltaique", "solaire", "borne irve", "pompe a chaleur", "geothermie", "audit energetique", "eolien", "biomasse")):
        return "energie"
    if any(k in text_blob for k in ("entrepot", "usine", "ligne de production", "batiment industriel", "charpente metallique", "haute tension", "atelier industriel")):
        return "industrie"
    return "btp"


def _infer_features_from_text(description: str, existing: dict[str, Any]) -> dict[str, Any]:
    """Complète les caractéristiques manquantes de manière déterministe depuis le texte."""
    text = _norm(description)
    features = dict(existing)

    # Détection lot unique sur construction neuve en premier lieu
    if features.get("lot_unique_sur_neuf") is None:
        single_lot_markers = (
            "uniquement", "seulement", "juste le lot", "juste l'", "juste la",
            "pour l'electricite", "pour la plomberie", "pour le chauffage",
            "pour la peinture", "pour le carrelage", "lot electricite", "lot plomberie",
            "lot unique",
        )
        if any(k in text for k in single_lot_markers):
            features["lot_unique_sur_neuf"] = True

    # Détection nature projet si non spécifiée
    if not features.get("nature_projet"):
        if any(k in text for k in ("construction neuve", "construire une maison", "faire construire", "construction d'un immeuble", "construction d'une maison", "batiment neuf", "construction complete", "batiment industriel", "batiment commercial")):
            features["nature_projet"] = "construction_neuve"
        elif any(k in text for k in ("renovation complete", "renover entierement", "renovation totale", "rehabilitation complete", "tout refaire")):
            features["nature_projet"] = "renovation_complete"
        elif any(k in text for k in ("extension", "surelevation", "agrandissement", "gros oeuvre", "ravalement complet", "toiture complete", "refection totale de toiture")):
            features["nature_projet"] = "gros_chantier"
        elif any(k in text for k in ("renovation", "refaire la salle de bain", "refaire la cuisine", "amenagement de combles", "isolation complete", "installation complete")):
            features["nature_projet"] = "renovation_partielle"
        elif any(k in text for k in ("remplacer", "remplacement", "installer un", "changer la chaudiere", "changer le chauffe-eau", "tableau electrique", "pose de fenetre", "pose de carrelage")):
            features["nature_projet"] = "remplacement_equipement"
        elif any(k in text for k in ("fuite", "panne", "debouchage", "serrure bloquee", "coupure", "depannage", "reparer une prise", "robinet qui fuit")):
            features["nature_projet"] = "depannage"

    # Détection type de bâtiment
    if not features.get("type_batiment"):
        if "maison" in text or "villa" in text or "pavillon" in text:
            features["type_batiment"] = "maison_individuelle"
        elif "immeuble" in text or "copropriete" in text:
            features["type_batiment"] = "immeuble"
        elif "commercial" in text or "commerce" in text or "boutique" in text or "magasin" in text:
            features["type_batiment"] = "batiment_commercial"
        elif "industriel" in text or "usine" in text or "entrepot" in text or "hangar" in text:
            features["type_batiment"] = "batiment_industriel"

    # Détection surface si non fournie
    if features.get("surface_m2") is None:
        m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:m2|m²|metres carres)", text)
        if m:
            features["surface_m2"] = _to_float(m.group(1))

    return features


def classify_and_price_lead(raw_data: dict[str, Any] | None, ai_qualification: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    Détermine de façon déterministe la catégorie commerciale (et le prix serveur)
    ainsi que les métadonnées structurées du projet.

    Ne se base jamais uniquement sur le budget et ne classe jamais un lead
    au-delà de 50 € : la grille de lancement comporte exactement 4 niveaux
    (5 €, 10 €, 30 €, 50 €).
    """
    raw_data = raw_data or {}
    ai_q = ai_qualification or {}

    description = str(
        ai_q.get("description_qualifiee")
        or raw_data.get("description")
        or ""
    ).strip()
    type_travaux = _norm(ai_q.get("type_travaux") or raw_data.get("type_travaux") or "autre")
    urgence = _norm(ai_q.get("urgence") or raw_data.get("urgence") or "normale")

    details_in = dict(ai_q.get("project_details") or {})
    # Fusionner les champs éventuels directement passés au niveau racine de ai_q ou raw_data
    for key in (
        "nature_projet",
        "etendue_projet",
        "complexite",
        "type_batiment",
        "surface_m2",
        "nombre_batiments",
        "nb_equipements",
        "duree_estimee_jours",
        "corps_metier",
        "nb_corps_metier",
        "stade_projet",
        "lot_unique_sur_neuf",
        "construction_complete_confirmee",
        "sector",
    ):
        if key not in details_in or details_in[key] is None:
            if key in ai_q and ai_q[key] is not None:
                details_in[key] = ai_q[key]
            elif key in raw_data and raw_data[key] is not None:
                details_in[key] = raw_data[key]

    if details_in.get("surface_m2") is None and raw_data.get("surface_estimee") is not None:
        details_in["surface_m2"] = _to_float(raw_data.get("surface_estimee"))

    features = _infer_features_from_text(
        f"{description} {raw_data.get('description', '')}",
        details_in,
    )

    sector = _detect_sector(type_travaux, _norm(description), features.get("sector"))
    nature = _norm(features.get("nature_projet"))
    etendue = _norm(features.get("etendue_projet"))
    complexite = _norm(features.get("complexite"))
    type_batiment = _norm(features.get("type_batiment"))
    stade_projet = _norm(features.get("stade_projet"))
    surface_m2 = _to_float(features.get("surface_m2"))
    duree_jours = _to_int(features.get("duree_estimee_jours"))
    nb_equipements = _to_int(features.get("nb_equipements"))
    budget_estime = _to_int(ai_q.get("budget_estime") or raw_data.get("budget_estime"))

    corps_metier = features.get("corps_metier") or []
    if isinstance(corps_metier, str):
        corps_metier = [c.strip() for c in corps_metier.split(",") if c.strip()]
    nb_corps = _to_int(features.get("nb_corps_metier")) or (len(corps_metier) if corps_metier else 1)

    # Normalisation explicite des booléens (bool("false") est True en Python).
    lot_unique_sur_neuf = _to_bool(features.get("lot_unique_sur_neuf"))
    construction_complete_flag = _to_bool(
        features.get("construction_complete_confirmee")
    ) or etendue == "construction_complete"

    category = "intermediaire"
    reason = "Intervention technique standard par défaut."
    confidence = "medium"
    needs_human_review = False

    is_new_build = nature in ("construction_neuve", "construction_complete")

    # ─── RÈGLE 1 : CONSTRUCTION / PROJET NEUF COMPLET (plafonné à 50 €) ───
    # La grille de lancement ne comporte pas de niveau à 100 € : un projet
    # de construction complète reste un « gros_projet » (50 €).
    if is_new_build and not lot_unique_sur_neuf and etendue not in ("lot_unique", "intervention_limitee", "partielle"):
        has_building_type = type_batiment in VALID_BUILDING_TYPES
        has_scale = (surface_m2 is not None and surface_m2 >= 20) or (_to_int(features.get("nombre_batiments")) or 0) >= 1
        has_stage = stade_projet in ALL_PROJECT_STAGES
        has_trades = nb_corps >= 2 or len(corps_metier) >= 2 or "entreprise generale" in _norm(description) or "cle en main" in _norm(description) or "complete" in _norm(description)

        if construction_complete_flag and has_building_type and has_scale and has_stage and has_trades:
            category = "gros_projet"
            confidence = "high"
            reason = f"Construction neuve complète confirmée ({type_batiment}, {surface_m2 or '?'} m2, stade: {stade_projet}) : facturée au niveau maximum de la grille (50 €)."
        elif construction_complete_flag or etendue == "construction_complete":
            # Ambigu ou insuffisamment qualifié : plafonné à 50 € avec revue.
            category = "gros_projet"
            needs_human_review = True
            confidence = "low"
            reason = "Construction neuve déclarée mais informations clés incomplètes (type bâtiment, surface, stade ou lots) : plafonné à 50 € et signalé pour vérification."
        else:
            # Construction neuve mentionnée sans confirmation de projet complet.
            category = "gros_projet"
            needs_human_review = True
            confidence = "low"
            reason = "Demande liée à une construction neuve sans confirmation d'un projet complet clé en main."

    # ─── RÈGLE 2 : LOT UNIQUE SUR CONSTRUCTION NEUVE (30 €) ───
    # Prioritaire sur les critères de surface ou de bâtiment neuf :
    # une prestation limitée à un seul lot d'une construction neuve relève du lot (30 €).
    elif is_new_build and (lot_unique_sur_neuf or etendue in ("lot_unique", "intervention_limitee")):
        category = "projet_moyen"
        confidence = "high"
        reason = "Prestation ciblée sur un seul lot d'une construction neuve : classée selon l'ampleur réelle du lot (30 €)."

    # ─── RÈGLE 3 : GROS PROJET / GROS CHANTIER (50 €) ───
    elif (
        nature in ("renovation_complete", "gros_chantier", "extension", "surelevation", "gros_oeuvre")
        or etendue in ("complete", "grande_ampleur", "gros_chantier")
        or (nb_corps >= 3)
        or (surface_m2 is not None and surface_m2 >= 80 and nature not in ("depannage", "remplacement_equipement"))
        or (duree_jours is not None and duree_jours >= 15)
        or (complexite == "elevee" and nb_corps >= 2)
    ):
        category = "gros_projet"
        confidence = "high"
        if nature == "renovation_complete":
            reason = "Rénovation complète classée en Gros projet / gros chantier (jamais au-delà de 50 €)."
        else:
            reason = "Chantier de grande ampleur, multi-lots ou longue durée."

    # ─── RÈGLE 4 : PROJET MOYEN (30 €) ───
    elif (
        nature in ("renovation_partielle", "installation_complete")
        or etendue == "moyenne"
        or nb_corps == 2
        or (duree_jours is not None and 3 <= duree_jours < 15)
        or (nb_equipements is not None and nb_equipements >= 3)
        or (complexite == "elevee")
        or (surface_m2 is not None and 15 <= surface_m2 < 80 and nature not in ("depannage", "petite_reparation", "remplacement_equipement"))
    ):
        category = "projet_moyen"
        confidence = "high"
        reason = "Rénovation partielle, installation complète ou projet technique d'ampleur moyenne."

    # ─── RÈGLE 5 : REMPLACEMENT D'ÉQUIPEMENT / INTERMEDIAIRE (10 €) ───
    elif (
        nature in ("remplacement_equipement", "intervention_intermediaire")
        or (nb_equipements is not None and 1 <= nb_equipements <= 2 and nature not in ("depannage", "petite_reparation"))
    ):
        category = "intermediaire"
        confidence = "high"
        reason = "Remplacement d'équipement simple ou intervention technique intermédiaire."

    # ─── RÈGLE 6 : DÉPANNAGE / PETITE INTERVENTION (5 €) ───
    elif (
        nature in ("depannage", "petite_reparation")
        or etendue == "ponctuelle"
        or (complexite == "faible" and nb_corps == 1 and (duree_jours is None or duree_jours <= 1) and (nb_equipements is None or nb_equipements <= 1))
        or (urgence == "immediate" and nature not in ("gros_chantier", "renovation_complete", "renovation_partielle", "remplacement_equipement") and nb_corps == 1 and (nb_equipements is None or nb_equipements <= 1))
    ):
        category = "depannage"
        confidence = "high"
        reason = "Intervention ponctuelle, dépannage rapide ou petite réparation."

    # ─── RÈGLE 7 : DÉFAUT INTERMÉDIAIRE (10 €) ───
    else:
        category = "intermediaire"
        confidence = "medium" if len(description) >= 20 else "low"
        if confidence == "low":
            needs_human_review = True
        reason = "Intervention technique standard par défaut."

    cat_info = LEAD_CATEGORIES[category]
    structured_details = {
        "sector": sector,
        "nature_projet": nature or "non_precise",
        "etendue_projet": etendue or "non_precise",
        "complexite": complexite or "moyenne",
        "type_batiment": type_batiment or None,
        "surface_m2": surface_m2,
        "nombre_batiments": _to_int(features.get("nombre_batiments")),
        "nb_equipements": nb_equipements,
        "duree_estimee_jours": duree_jours,
        "corps_metier": corps_metier,
        "nb_corps_metier": nb_corps,
        "stade_projet": stade_projet or None,
        "lot_unique_sur_neuf": lot_unique_sur_neuf,
        "construction_complete_confirmee": construction_complete_flag,
        "budget_estime": budget_estime,
    }

    return {
        "sector": sector,
        "project_category": cat_info["code"],
        "project_category_label": cat_info["label"],
        "price_cents": cat_info["price_cents"],
        "price_eur": cat_info["price_eur"],
        "pricing_rule_reason": reason,
        "classification_confidence": confidence,
        "needs_human_review": needs_human_review,
        "project_details": structured_details,
    }


def evaluate_lead_quality(raw_data: dict[str, Any] | None, ai_qualification: dict[str, Any] | None = None, pricing_result: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    Évalue la qualité et la complétude du lead (0-100) indépendamment de son prix.
    """
    raw_data = raw_data or {}
    ai_q = ai_qualification or {}
    details = (pricing_result or {}).get("project_details") or {}

    score = 0
    signals: list[str] = []

    nom = str(raw_data.get("nom") or "").strip()
    tel = str(raw_data.get("telephone") or ai_q.get("contact") or "").strip()
    email = str(raw_data.get("email") or "").strip()
    ville = str(ai_q.get("localisation") or raw_data.get("adresse") or raw_data.get("ville") or "").strip()
    desc = str(ai_q.get("description_qualifiee") or raw_data.get("description") or "").strip()

    if tel:
        score += 20
        signals.append("telephone_fourni")
    if email:
        score += 10
        signals.append("email_fourni")
    if nom and nom.lower() != "anonyme":
        score += 5
        signals.append("nom_renseigne")
    if ville:
        score += 20
        signals.append("localisation_precise")
    if len(desc) >= 40:
        score += 15
        signals.append("description_detaillee")
    elif len(desc) >= 15:
        score += 8
    if ai_q.get("qualification_complete") is True:
        score += 10
        signals.append("besoin_confirme")
    if details.get("surface_m2") or details.get("nb_equipements") or details.get("duree_estimee_jours"):
        score += 8
        signals.append("volume_estime")
    if details.get("budget_estime") or raw_data.get("budget_estime"):
        score += 6
        signals.append("budget_renseigne")
    if details.get("stade_projet") or raw_data.get("photos"):
        score += 6
        signals.append("contexte_projet")

    score = min(100, score)
    if score >= 75:
        level = "elevee"
    elif score >= 45:
        level = "moyenne"
    else:
        level = "faible"

    return {
        "quality_score": score,
        "quality_level": level,
        "quality_signals": signals,
    }
