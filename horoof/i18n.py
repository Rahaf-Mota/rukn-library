"""Minimal translation layer: Arabic is the SOURCE language, so an Arabic message is its own key.

    t("مرحبًا {name}", name=...)   -> the message in the current request's language (Arabic text is returned as-is)
    N_("...")                      -> marks a message that is translated later (module-level constants)

The English catalog lives in horoof/translations_en.py. A message missing from it falls back to the Arabic text (never
an error at runtime); tests/test_i18n.py fails the build if any message used in code, templates or JavaScript is missing.
The current language is a context variable set once per request (web/common.py); outside a request it is Arabic.
Book titles, authors, descriptions and every other piece of dataset text are never translated.
"""
from __future__ import annotations

import contextvars

SUPPORTED = ("ar", "en")
DEFAULT = "ar"
DIRECTIONS = {"ar": "rtl", "en": "ltr"}
NATIVE_NAMES = {"ar": "العربية", "en": "English"}       # each language is always named in its own script

_current: contextvars.ContextVar[str] = contextvars.ContextVar("horoof_language", default=DEFAULT)


def set_language(lang: str | None) -> str:
    lang = lang if lang in SUPPORTED else DEFAULT
    _current.set(lang)
    return lang


def get_language() -> str:
    return _current.get()


def direction(lang: str | None = None) -> str:
    return DIRECTIONS[lang or get_language()]


def _catalog() -> dict[str, str]:
    from .translations_en import EN
    return EN


def N_(msg: str) -> str:
    """Mark a message for extraction without translating it now."""
    return msg


def t(msg: str, **params) -> str:
    out = msg
    if get_language() == "en":
        out = _catalog().get(msg, msg)
    return out.format(**params) if params else out


def localized(ar: str | None, en: str | None) -> str | None:
    """A dataset name that exists in both languages (genres, goals): the English one when the page is English."""
    return en if get_language() == "en" and en else ar


def digits(value) -> str:
    """Arabic-Indic digits on Arabic pages, ordinary digits on English pages."""
    from .ml.textutil import ar_digits
    return ar_digits(value) if get_language() == "ar" else str(value)
