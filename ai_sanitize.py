"""
BâtiSwift AI — ai_sanitize.py
Validation et normalisation des réponses de l'IA avant enregistrement/affichage.
Principe : on ne fait jamais confiance au modèle. Les montants sont reconvertis en centimes (Decimal),
les statuts sont limités à des listes fermées, les chaînes sont tronquées, les incohérences sont recalculées
côté serveur. Fonctions pures et testées (tests/test_ai_sanitize.py).
"""
from decimal import Decimal, ROUND_HALF_UP

from ai_utils import as_list, as_str, parse_iso_date, to_cents, to_decimal, cents_to_eur_str

CATEGORIES = ("gros_oeuvre", "plomberie", "electricite", "menuiserie", "peinture",
              "isolation", "outillage", "location", "autre")
STATUTS_EXTRA = ("confirme", "probable", "a_verifier")


def _qty(value):
    d = to_decimal(value)
    return format(d.normalize(), "f") if d is not None else None


def _str_list(raw, n=30, m=400):
    return [s for s in (as_str(x, m) for x in as_list(raw, n)) if s]


def _lines(raw):
    out = []
    for l in as_list(raw, 200):
        if not isinstance(l, dict):
            continue
        designation = as_str(l.get("designation"), 200)
        if not designation:
            continue
        out.append({"designation": designation, "quantite": _qty(l.get("quantite")),
                    "unite": as_str(l.get("unite"), 20) or None,
                    "prix_unitaire_cents": to_cents(l.get("prix_unitaire_ht")),
                    "total_ht_cents": to_cents(l.get("total_ht"))})
    return out


def sanitize_quote_result(obj):
    postes = _lines(obj.get("postes"))
    total_ht, total_ttc = to_cents(obj.get("total_ht")), to_cents(obj.get("total_ttc"))
    anomalies = []
    for a in as_list(obj.get("anomalies"), 30):
        if isinstance(a, dict) and as_str(a.get("message"), 400):
            anomalies.append({"niveau": "attention" if a.get("niveau") == "attention" else "info",
                              "message": as_str(a.get("message"), 400), "poste": as_str(a.get("poste"), 120) or None,
                              "origine": "ia"})
    # Contrôle recalculé côté serveur, indépendant de l'IA
    totals = [p["total_ht_cents"] for p in postes if p["total_ht_cents"] is not None]
    if total_ht is not None and postes and len(totals) == len(postes):
        s = sum(totals)
        if abs(s - total_ht) > max(2, len(postes)):
            anomalies.append({"niveau": "attention", "origine": "serveur", "poste": None,
                              "message": f"La somme des postes ({cents_to_eur_str(s)} € HT) diffère du total HT indiqué "
                                         f"({cents_to_eur_str(total_ht)} € HT) : à vérifier."})
    if not postes:
        anomalies.append({"niveau": "info", "origine": "serveur", "poste": None,
                          "message": "Aucun poste n'a pu être extrait : le document est peut-être illisible ou incomplet."})
    return {"synthese": as_str(obj.get("synthese"), 1200), "type_travaux": as_str(obj.get("type_travaux"), 120) or None,
            "postes": postes, "total_ht_cents": total_ht, "total_ttc_cents": total_ttc,
            "delai": as_str(obj.get("delai"), 200) or None, "anomalies": anomalies,
            "informations_manquantes": _str_list(obj.get("informations_manquantes")),
            "questions_client": _str_list(obj.get("questions_client")),
            "points_vigilance": _str_list(obj.get("points_vigilance")),
            "limites": _str_list(obj.get("limites"))}


def sanitize_invoice_result(obj):
    cat = as_str(obj.get("categorie"), 40)
    lis = as_str(obj.get("lisibilite"), 10)
    return {"fournisseur": as_str(obj.get("fournisseur"), 150) or None, "numero": as_str(obj.get("numero"), 80) or None,
            "date_facture": parse_iso_date(obj.get("date_facture")),
            "categorie": cat if cat in CATEGORIES else "autre",
            "total_ht_cents": to_cents(obj.get("total_ht")), "tva_cents": to_cents(obj.get("tva")),
            "total_ttc_cents": to_cents(obj.get("total_ttc")), "lines": _lines(obj.get("lignes")),
            "lisibilite": lis if lis in ("bonne", "moyenne", "faible") else "moyenne"}


def sanitize_extra_result(obj):
    elements, tot = [], {"confirme": 0, "probable": 0}
    sans_montant = 0
    for e in as_list(obj.get("elements"), 60):
        if not isinstance(e, dict) or not as_str(e.get("libelle"), 200):
            continue
        statut = e.get("statut") if e.get("statut") in STATUTS_EXTRA else "a_verifier"
        justification = as_str(e.get("justification"), 600)
        if not justification:               # pas de justification → jamais présenté comme confirmé/probable
            statut = "a_verifier"
        qte, pu, montant = _qty(e.get("quantite")), to_cents(e.get("prix_unitaire_ht")), to_cents(e.get("montant_ht"))
        origine = "document" if montant is not None else None
        if montant is None and qte is not None and pu is not None:
            montant = int((Decimal(qte) * pu).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            origine = "calcule"            # quantité × prix unitaire, tous deux fournis dans les données
        if montant is None:
            sans_montant += 1
        elif statut in tot:
            tot[statut] += montant
        elements.append({"libelle": as_str(e.get("libelle"), 200), "statut": statut, "justification": justification,
                         "quantite": qte, "unite": as_str(e.get("unite"), 20) or None, "prix_unitaire_cents": pu,
                         "montant_ht_cents": montant, "origine_montant": origine})
    return {"resume": as_str(obj.get("resume"), 1000), "elements": elements,
            "dans_le_perimetre": _str_list(obj.get("dans_le_perimetre")),
            "informations_manquantes": _str_list(obj.get("informations_manquantes")),
            "limites": _str_list(obj.get("limites")),
            "total_confirme_cents": tot["confirme"], "total_probable_cents": tot["probable"],
            "elements_sans_montant": sans_montant}


def sanitize_photo_result(obj):
    return {"description": as_str(obj.get("description"), 1500), "avancement": as_str(obj.get("avancement"), 600) or None,
            "observations": _str_list(obj.get("observations")), "points_a_verifier": _str_list(obj.get("points_a_verifier")),
            "limites": _str_list(obj.get("limites"))}


def sanitize_audio_result(obj):
    return {"transcription": as_str(obj.get("transcription"), 12000), "langue": as_str(obj.get("langue"), 10) or None,
            "passages_incertains": _str_list(obj.get("passages_incertains"))}


def sanitize_report_result(obj):
    return {"titre": as_str(obj.get("titre"), 150) or "Compte rendu de chantier", "resume": as_str(obj.get("resume"), 1200),
            "avancement": _str_list(obj.get("avancement")), "difficultes": _str_list(obj.get("difficultes")),
            "decisions": _str_list(obj.get("decisions")), "a_faire": _str_list(obj.get("a_faire")),
            "points_a_confirmer": _str_list(obj.get("points_a_confirmer"))}


def report_to_text(r):
    parts = [r["titre"], "", r["resume"]]
    for label, key in (("Avancement", "avancement"), ("Difficultés", "difficultes"), ("Décisions", "decisions"),
                       ("À faire", "a_faire"), ("Points à confirmer", "points_a_confirmer")):
        if r[key]:
            parts += ["", label + " :"] + [f"- {x}" for x in r[key]]
    return "\n".join(parts).strip()
