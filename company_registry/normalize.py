"""Normalisation linguistique, juridique et documentaire des entreprises.

Gere : casse, accents, espaces, ponctuation, abreviations, suffixes juridiques
internationaux, translitterations simples et validation de format des
identifiants officiels (SIREN, SIRET, LEI, ORGNR, Y-tunnus, CRN, VAT, CIK).
"""

from __future__ import annotations

import re
import unicodedata

# Suffixes juridiques courants a travers l'Europe et l'international
LEGAL_SUFFIXES: tuple[str, ...] = (
    # FR / BE / CH / LU
    "sas", "sasu", "sarl", "eurl", "sa", "snc", "sci", "sca", "scs", "scop",
    "selarl", "selas", "ei", "eirl", "srl", "sprl", "scrl", "scomm", "sarl-s",
    "societe par actions simplifiee", "societe a responsabilite limitee",
    "societe anonyme", "entreprise individuelle", "auto entrepreneur",
    # DE / AT / CH
    "gmbh", "ug", "ag", "kg", "ohg", "gbr", "kgaa", "se", "ev", "mbh",
    "co kg", "gmbh co kg",
    # GB / IE / US / CA / AU
    "ltd", "limited", "plc", "llp", "llc", "lp", "inc", "incorporated",
    "corp", "corporation", "co", "company", "pty", "pty ltd",
    # Nordics
    "oy", "oyj", "ab", "as", "asa", "aps", "ivs", "ky", "ay", "da", "ans", "enk",
    # NL / ES / IT / PT
    "bv", "nv", "vof", "cv", "sl", "slu", "sll", "srl", "srls", "spa", "sapa",
    "sas", "snc", "lda", "sa", "unipessoal",
    # Global
    "holding", "holdings", "group", "groupe",
)

COMMON_ABBREVIATIONS: dict[str, str] = {
    "ste": "societe",
    "st": "saint",
    "ets": "etablissements",
    "etab": "etablissement",
    "cie": "compagnie",
    "intl": "international",
    "int": "international",
    "nat": "national",
    "assoc": "association",
    "trav": "travaux",
    "bat": "batiment",
    "const": "construction",
    "constr": "construction",
    "elec": "electricite",
    "plomb": "plomberie",
    "menuis": "menuiserie",
    "macon": "maconnerie",
    "renov": "renovation",
    "gen": "generale",
    "svc": "services",
    "svcs": "services",
    "tech": "technologies",
}

_PUNCT_RE = re.compile(r"[^\w\s]", flags=re.UNICODE)
_SPACE_RE = re.compile(r"\s+")
_ALNUM_RE = re.compile(r"[^A-Z0-9]")

# Pre-tri des suffixes les plus longs en premier
_SORTED_SUFFIX_TOKENS: tuple[tuple[str, ...], ...] = tuple(
    sorted(
        {
            tuple(s.lower().split())
            for s in LEGAL_SUFFIXES
            if s.strip()
        },
        key=lambda t: (-len(t), -len(" ".join(t))),
    )
)


def fold_text(value: str | None) -> str:
    """Minuscules, suppression des accents/diacritiques et translitteration de base."""
    if not value:
        return ""
    text = str(value).strip()
    # Replacements pre-NFKD pour ligatures et caracteres non decomposables
    replacements = {
        "œ": "oe", "Œ": "oe",
        "æ": "ae", "Æ": "ae",
        "ß": "ss",
        "ø": "o", "Ø": "o",
        "ł": "l", "Ł": "l",
        "đ": "d", "Đ": "d",
        "&": " and ",
    }
    for src, dst in replacements.items():
        text = text.replace(src, dst)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower()
    # Preserve les sigles juridiques pointes (ex: S.A.S. -> sas, S.A.R.L. -> sarl)
    text = re.sub(r"\b(?:[a-z]\.){2,}", lambda m: m.group(0).replace(".", ""), text)
    text = _PUNCT_RE.sub(" ", text)
    text = _SPACE_RE.sub(" ", text).strip()
    return text


def normalize_country_code(country: str | None) -> str | None:
    if not country:
        return None
    raw = fold_text(country).upper()
    aliases = {
        "FRANCE": "FR",
        "BELGIQUE": "BE", "BELGIUM": "BE",
        "SUISSE": "CH", "SWITZERLAND": "CH",
        "LUXEMBOURG": "LU",
        "ALLEMAGNE": "DE", "GERMANY": "DE",
        "ESPAGNE": "ES", "SPAIN": "ES",
        "ITALIE": "IT", "ITALY": "IT",
        "PORTUGAL": "PT",
        "PAYS BAS": "NL", "NETHERLANDS": "NL",
        "NORVEGE": "NO", "NORWAY": "NO",
        "FINLANDE": "FI", "FINLAND": "FI",
        "SUEDE": "SE", "SWEDEN": "SE",
        "ROYAUME UNI": "GB", "UNITED KINGDOM": "GB", "UK": "GB",
        "ETATS UNIS": "US", "UNITED STATES": "US", "USA": "US",
        "CANADA": "CA",
        "MAROC": "MA", "MOROCCO": "MA",
        "ALGERIE": "DZ", "ALGERIA": "DZ",
        "TUNISIE": "TN", "TUNISIA": "TN",
        "SENEGAL": "SN",
        "COTE D IVOIRE": "CI",
    }
    if raw in aliases:
        return aliases[raw]
    if len(raw) == 2 and raw.isalpha():
        return raw
    return None


def expand_abbreviations(folded_text: str) -> str:
    if not folded_text:
        return ""
    tokens = [COMMON_ABBREVIATIONS.get(tok, tok) for tok in folded_text.split()]
    return " ".join(tokens)


def strip_legal_suffixes(folded_text: str) -> str:
    """Retire les formes juridiques en fin ou debut de raison sociale."""
    tokens = folded_text.split()
    changed = True
    while changed and len(tokens) > 1:
        changed = False
        for suffix in _SORTED_SUFFIX_TOKENS:
            n = len(suffix)
            if len(tokens) > n and tuple(tokens[-n:]) == suffix:
                tokens = tokens[:-n]
                changed = True
                break
            if len(tokens) > n and tuple(tokens[:n]) == suffix:
                tokens = tokens[n:]
                changed = True
                break
    return " ".join(tokens)


def normalize_legal_name(name: str | None, *, strip_suffix: bool = True) -> str:
    """Forme canonique comparable d'une raison sociale."""
    folded = fold_text(name)
    if not folded:
        return ""
    if strip_suffix:
        folded = strip_legal_suffixes(folded)
    folded = expand_abbreviations(folded)
    # Retire les connecteurs neutres apres expansion
    tokens = [t for t in folded.split() if t not in {"et", "and", "de", "du", "la", "le", "les", "des", "the"}]
    return " ".join(tokens) if tokens else folded


def normalize_address_text(value: str | None) -> str:
    folded = fold_text(value)
    replacements = {
        "av": "avenue",
        "ave": "avenue",
        "bd": "boulevard",
        "blvd": "boulevard",
        "rte": "route",
        "imp": "impasse",
        "pl": "place",
        "ch": "chemin",
        "str": "street",
        "st": "street",
        "rd": "road",
    }
    tokens = [replacements.get(tok, tok) for tok in folded.split()]
    return " ".join(tokens)


def normalize_postal_code(value: str | None) -> str:
    if not value:
        return ""
    return _ALNUM_RE.sub("", str(value).upper())


def canonicalize_identifier(value: str | None, id_type: str | None = None) -> str:
    if not value:
        return ""
    cleaned = _ALNUM_RE.sub("", str(value).upper())
    t = (id_type or "").upper()
    if t == "CRN" and cleaned.isdigit() and len(cleaned) < 8:
        cleaned = cleaned.zfill(8)
    if t == "CIK" and cleaned.isdigit() and len(cleaned) < 10:
        cleaned = cleaned.zfill(10)
    return cleaned


def _luhn_valid(digits: str) -> bool:
    if not digits.isdigit():
        return False
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        d = int(ch)
        if idx % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _no_orgnr_valid(digits: str) -> bool:
    if not (len(digits) == 9 and digits.isdigit()):
        return False
    weights = (3, 2, 7, 6, 5, 4, 3, 2)
    total = sum(int(d) * w for d, w in zip(digits[:8], weights))
    remainder = total % 11
    check = 0 if remainder == 0 else 11 - remainder
    return check < 10 and check == int(digits[8])


def _fi_ytunnus_valid(raw: str) -> bool:
    compact = canonicalize_identifier(raw, "YTUNNUS")
    if not (len(compact) == 8 and compact.isdigit()):
        return False
    weights = (7, 9, 10, 5, 8, 4, 2)
    total = sum(int(d) * w for d, w in zip(compact[:7], weights))
    remainder = total % 11
    if remainder == 1:
        return False
    check = 0 if remainder == 0 else 11 - remainder
    return check == int(compact[7])


def validate_identifier_format(
    id_type: str | None,
    value: str | None,
    country_code: str | None = None,
) -> tuple[bool, str, str | None]:
    """Valide le format et la cle de controle locale lorsqu'elle est connue.

    Retourne (valide, identifiant_normalise, motif_erreur).
    """
    t = (id_type or "").strip().upper()
    norm = canonicalize_identifier(value, t)
    if not norm:
        return False, "", "empty_identifier"

    if t == "SIREN":
        if len(norm) == 9 and norm.isdigit() and _luhn_valid(norm):
            return True, norm, None
        return False, norm, "invalid_siren_format_or_checksum"

    if t == "SIRET":
        # Exception historique La Poste (356000000*) non Luhn sur SIRET
        if len(norm) == 14 and norm.isdigit() and (
            norm.startswith("356000000") or _luhn_valid(norm)
        ):
            return True, norm, None
        return False, norm, "invalid_siret_format_or_checksum"

    if t == "LEI":
        if len(norm) == 20 and norm.isalnum():
            return True, norm, None
        return False, norm, "invalid_lei_format"

    if t == "ORGNR":
        if _no_orgnr_valid(norm):
            return True, norm, None
        return False, norm, "invalid_no_orgnr_checksum"

    if t == "YTUNNUS":
        if _fi_ytunnus_valid(norm):
            return True, f"{norm[:7]}-{norm[7]}", None
        return False, norm, "invalid_fi_ytunnus_checksum"

    if t == "CRN":
        if len(norm) == 8 and norm.isalnum():
            return True, norm, None
        return False, norm, "invalid_uk_crn_format"

    if t == "VAT":
        cc = normalize_country_code(country_code) or ""
        if len(norm) >= 4 and norm[:2].isalpha():
            return True, norm, None
        if cc and len(norm) >= 2:
            return True, f"{cc}{norm}", None
        return False, norm, "invalid_vat_format"

    if t == "CIK":
        if len(norm) == 10 and norm.isdigit():
            return True, norm, None
        return False, norm, "invalid_sec_cik_format"

    # Identifiant generique / autre juridiction
    if 3 <= len(norm) <= 40:
        return True, norm, None
    return False, norm, "invalid_identifier_length"
