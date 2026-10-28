"""
BâtiSwift AI — ai_utils.py
Fonctions PURES (sans Flask ni base de données) : montants, dates, fichiers, JSON, contrôles de factures.
Testables isolément (voir tests/test_ai_utils.py).
"""
import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

# ─── Limites de fichiers ────────────────────────────────────
MAX_DOC_BYTES = 10 * 1024 * 1024    # PDF / images
MAX_AUDIO_BYTES = 15 * 1024 * 1024  # notes vocales
MAX_TEXT_CHARS = 30000
MAX_MONEY_CENTS = 10 ** 12          # garde-fou : 10 milliards d'euros

DOC_MIMES = {"application/pdf", "image/jpeg", "image/png", "image/webp"}
IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp"}
AUDIO_MIMES = {"audio/mpeg", "audio/wav", "audio/ogg", "audio/mp4", "audio/webm"}

VAT_RATES = (Decimal("0"), Decimal("2.1"), Decimal("5.5"), Decimal("10"), Decimal("20"))


class ValidationError(ValueError):
    """Erreur de validation destinée à l'utilisateur (message affichable)."""


# ─── Fichiers : le type est déterminé par le CONTENU, jamais par le navigateur ───
def sniff_mime(data: bytes):
    if not data or len(data) < 12:
        return None
    if data[:4] == b"%PDF":
        return "application/pdf"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data[:3] == b"ID3" or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio/mpeg"
    if data[:4] == b"OggS":
        return "audio/ogg"
    if data[4:8] == b"ftyp":
        return "audio/mp4"
    if data[:4] == b"\x1aE\xdf\xa3":
        return "audio/webm"
    return None


def validate_upload(data: bytes, allowed: set, max_bytes: int):
    """Retourne le mime réel ou lève ValidationError."""
    if not data:
        raise ValidationError("Fichier vide.")
    if len(data) > max_bytes:
        raise ValidationError(f"Fichier trop volumineux (maximum {max_bytes // (1024 * 1024)} Mo).")
    mime = sniff_mime(data)
    if mime not in allowed:
        raise ValidationError("Format de fichier non pris en charge.")
    return mime


def clean_text(value, max_chars=MAX_TEXT_CHARS, field="Texte"):
    text = str(value or "").replace("\x00", "").strip()
    if len(text) > max_chars:
        raise ValidationError(f"{field} trop long (maximum {max_chars} caractères).")
    return text


def clean_filename(name):
    base = re.sub(r"[^\w.\- ]", "_", str(name or "")).strip()[:120]
    return base or None


# ─── Montants : Decimal → centimes (entiers). Jamais de float stocké. ───
def to_cents(value):
    """Convertit 12,5 / '1 234,56 €' / 12.5 en centimes (int). None si non interprétable."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        raw = str(value)
    else:
        raw = str(value).strip()
    if not raw:
        return None
    raw = raw.replace("\u00a0", "").replace(" ", "").replace("€", "").replace("EUR", "")
    if "," in raw and "." in raw:
        # le dernier séparateur est le séparateur décimal
        if raw.rfind(",") > raw.rfind("."):
            raw = raw.replace(".", "").replace(",", ".")
        else:
            raw = raw.replace(",", "")
    else:
        raw = raw.replace(",", ".")
    try:
        dec = Decimal(raw)
    except InvalidOperation:
        return None
    if not dec.is_finite():
        return None
    if abs(dec) * 100 > MAX_MONEY_CENTS:  # contrôle AVANT quantize (1e30 faisait lever InvalidOperation)
        return None
    try:
        return int((dec * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except InvalidOperation:
        return None


def to_decimal(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value).replace(",", ".").replace(" ", ""))
        return dec if dec.is_finite() else None
    except InvalidOperation:
        return None


def parse_iso_date(value):
    """'2026-10-27' ou '27/10/2026' → date, sinon None."""
    if not value:
        return None
    s = str(value).strip()[:10]
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def cents_to_eur_str(cents):
    if cents is None:
        return None
    sign = "-" if cents < 0 else ""
    c = abs(cents)
    return f"{sign}{c // 100}.{c % 100:02d}"


# ─── Réponses IA : extraction prudente du JSON ──────────────
def extract_json(text):
    """Extrait un objet JSON d'une réponse de modèle (avec ou sans ```json). None si invalide."""
    if not text:
        return None
    s = text.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I)
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except (json.JSONDecodeError, TypeError):
        pass
    start, end = s.find("{"), s.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(s[start:end + 1])
            return obj if isinstance(obj, dict) else None
        except (json.JSONDecodeError, TypeError):
            return None
    return None


def as_list(value, max_items=200):
    return value[:max_items] if isinstance(value, list) else []


def as_str(value, max_len=2000):
    return str(value).strip()[:max_len] if value not in (None, "") else ""


# ─── Contrôles de cohérence d'une facture (à vérifier, jamais « fraude ») ───
def invoice_anomalies(inv, other_invoices=(), today=None):
    """
    inv : dict {fournisseur, numero, date_facture(date|None), total_ht_cents, tva_cents,
                total_ttc_cents, lines:[{total_ht_cents,...}]}
    Retourne une liste de {code, niveau, message}. Les messages décrivent un point À VÉRIFIER.
    """
    today = today or date.today()
    out = []
    tol = 2  # 2 centimes d'arrondi

    def add(code, niveau, msg):
        out.append({"code": code, "niveau": niveau, "message": msg})

    ht, tva, ttc = inv.get("total_ht_cents"), inv.get("tva_cents"), inv.get("total_ttc_cents")
    lines = inv.get("lines") or []

    if not inv.get("numero"):
        add("numero_absent", "info", "Numéro de facture non lu : à vérifier sur le document.")
    if not inv.get("date_facture"):
        add("date_absente", "info", "Date de facture non lue : à vérifier sur le document.")
    elif inv["date_facture"] > today:
        add("date_future", "attention", "La date de facture est dans le futur : à vérifier.")
    if ht is None and ttc is None:
        add("montant_absent", "attention", "Aucun montant total lu : la facture ne peut pas être comptabilisée.")
    if (ht is not None and ht < 0) or (ttc is not None and ttc < 0):
        add("montant_negatif", "info", "Montant négatif : avoir ou erreur de lecture, à vérifier.")

    if ht is not None and tva is not None and ttc is not None and abs(ht + tva - ttc) > tol:
        add("ht_tva_ttc", "attention",
            f"HT + TVA ({cents_to_eur_str(ht + tva)} €) ne correspond pas au TTC lu ({cents_to_eur_str(ttc)} €).")

    line_totals = [l.get("total_ht_cents") for l in lines if l.get("total_ht_cents") is not None]
    if ht is not None and line_totals and len(line_totals) == len(lines):
        s = sum(line_totals)
        if abs(s - ht) > max(tol, len(lines)):
            add("somme_lignes", "attention",
                f"La somme des lignes ({cents_to_eur_str(s)} € HT) diffère du total HT lu ({cents_to_eur_str(ht)} €) : "
                "lignes manquantes ou remise non lue, à vérifier.")

    if ht and tva is not None and ht > 0:
        rate = (Decimal(tva) / Decimal(ht) * 100)
        if all(abs(rate - r) > Decimal("0.6") for r in VAT_RATES):
            add("taux_tva", "info", f"Taux de TVA implicite de {rate:.1f} % : atypique, à vérifier.")

    for line in lines:
        q, pu, tot = to_decimal(line.get("quantite")), line.get("prix_unitaire_cents"), line.get("total_ht_cents")
        if q is not None and pu is not None and tot is not None:
            expected = int((q * pu).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            if abs(expected - tot) > max(tol, 1):
                add("ligne_incoherente", "info",
                    f"Ligne « {as_str(line.get('designation'), 60)} » : quantité × prix unitaire ≠ total de ligne.")
                break

    for o in other_invoices:
        same_num = inv.get("numero") and o.get("numero") == inv.get("numero")
        same_sup = (o.get("fournisseur") or "").strip().lower() == (inv.get("fournisseur") or "").strip().lower()
        if same_num and same_sup and inv.get("fournisseur"):
            add("doublon_possible", "attention",
                "Une facture du même fournisseur avec le même numéro existe déjà : doublon possible, à vérifier.")
            break
    return out


# ─── Synthèse budget / réel (centimes, entiers) ─────────────
def budget_summary(budget_cents, spent_cents, sale_cents=None):
    """Compare dépenses réelles et budget d'achats prévu. N'affirme jamais qu'une marge est « bonne »."""
    res = {"budget_achats_cents": budget_cents, "achats_reels_cents": spent_cents,
           "ecart_cents": None, "ecart_pct": None, "niveau": "inconnu", "messages": []}
    if budget_cents is None or budget_cents <= 0:
        res["messages"].append("Budget d'achats non renseigné : aucune comparaison prévu/réel possible.")
    else:
        ecart = spent_cents - budget_cents
        pct = float(Decimal(ecart) / Decimal(budget_cents) * 100)
        res["ecart_cents"], res["ecart_pct"] = ecart, round(pct, 1)
        if ecart > 0:
            res["niveau"] = "depassement"
            res["messages"].append(f"Dépassement du budget d'achats de {cents_to_eur_str(ecart)} € ({pct:.1f} %).")
        elif spent_cents * 100 >= budget_cents * 90:
            res["niveau"] = "vigilance"
            res["messages"].append("Plus de 90 % du budget d'achats est consommé.")
        else:
            res["niveau"] = "dans_le_budget"
            res["messages"].append("Achats enregistrés inférieurs au budget prévu (hors factures non encore importées).")
    if sale_cents is not None and sale_cents > 0:
        res["marge_sur_achats_cents"] = sale_cents - spent_cents
        res["messages"].append(
            "Marge calculée sur les achats importés uniquement : la main-d'œuvre, les frais et les achats non "
            "importés ne sont pas pris en compte. Elle ne reflète pas la marge réelle du chantier.")
    return res
