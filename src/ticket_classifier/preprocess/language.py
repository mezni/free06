from __future__ import annotations

import re

_VALID_LANG_RE = re.compile(r"^[a-z]{2}(?:-[A-Z]{2})?$")

_LANGUAGE_MARKERS: dict[str, set[str]] = {
    "es": {"hola", "gracias", "pedido", "factura", "reembolso", "envio", "envío", "cuenta", "por"},
    "fr": {
        "bonjour",
        "merci",
        "commande",
        "facture",
        "remboursement",
        "livraison",
        "compte",
        "avec",
    },
    "de": {
        "hallo",
        "danke",
        "bestellung",
        "rechnung",
        "rueckzahlung",
        "rückzahlung",
        "konto",
        "bitte",
    },
    "pt": {
        "ola",
        "olá",
        "obrigado",
        "obrigada",
        "pedido",
        "fatura",
        "reembolso",
        "entrega",
        "conta",
    },
}


def detect_language(text: str, language_hint: str | None = None) -> str:
    """Detect ISO 2-letter language code deterministically without external calls."""
    if language_hint:
        normalized_hint = language_hint.strip().lower().split("-")[0]
        if re.fullmatch(r"[a-z]{2}", normalized_hint):
            return normalized_hint

    # Non-Latin script quick checks
    if re.search(r"[\u0600-\u06FF]", text):
        return "ar"
    if re.search(r"[\u4E00-\u9FFF]", text):
        return "zh"
    if re.search(r"[\u3040-\u30FF]", text):
        return "ja"
    if re.search(r"[\uAC00-\uD7AF]", text):
        return "ko"

    tokens = set(re.findall(r"[a-zà-öø-ÿ]+", text.lower()))
    best_lang = "en"
    best_hits = 0
    for lang, markers in _LANGUAGE_MARKERS.items():
        hits = len(tokens & markers)
        if hits > best_hits:
            best_hits = hits
            best_lang = lang

    return best_lang if best_hits >= 2 else "en"
