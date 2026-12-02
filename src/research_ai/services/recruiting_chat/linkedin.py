"""LinkedIn profile links an email lookup may keep, without reading LinkedIn.

The lookup never fetches a LinkedIn page (``contact_lookup.DENIED_HOSTS``). It
keeps a profile URL only when a page it read links to it, or when a web search
result for that URL names the person (``names_person``).
"""

import re
import unicodedata
from urllib.parse import urlsplit

# A public profile: /in/<slug>, optionally followed by a language code.
_PROFILE_PATH = re.compile(
    r"/in/([A-Za-z0-9_%-]{3,200})(?:/[a-z]{2}(?:[-_][a-z]{2})?)?/?", re.IGNORECASE
)
# A profile link in raw HTML or text; ``linkedin_profile`` decides what counts.
LINKEDIN_LINK = re.compile(
    r"https?://(?:[a-z0-9-]+\.)?linkedin\.com/in/[^\s\"'<>()\[\]]+", re.IGNORECASE
)
_LETTERS = re.compile(r"[^\W\d_]+")


def linkedin_profile(url) -> str | None:
    """``url`` as ``https://www.linkedin.com/in/<slug>``, or ``None`` if it is
    not a LinkedIn profile address."""
    try:
        parts = urlsplit(str(url or "").strip())
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if host != "linkedin.com" and not host.endswith(".linkedin.com"):
        return None
    match = _PROFILE_PATH.fullmatch(parts.path)
    if not match:
        return None
    return f"https://www.linkedin.com/in/{match.group(1).lower()}"


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def names_person(name: str, text: str) -> bool:
    """Whether ``text`` names the person: two of their names as whole words
    (the one name, if they have only one), ignoring accents, case and initials.
    """
    names = list(dict.fromkeys(w for w in _LETTERS.findall(_fold(name)) if len(w) > 1))
    if not names:
        return False
    words = set(_LETTERS.findall(_fold(text)))
    return sum(1 for word in names if word in words) >= min(2, len(names))
