"""
news_utils.py
=============
Helpers for cleaning, classifying, and paginating the two NEPSE news feeds:

    - news-and-alerts   (getNewsAlerts)        -> messageTitle / messageBody
    - company-news      (getCorporateDisclosure) -> newsHeadline / newsBody

Two things make these feeds awkward to consume raw:

  1. The bodies are HTML fragments stuffed with inline styles, &nbsp; entities
     and Apple-interchange line breaks. `strip_html` reduces them to clean,
     single-spaced plain text.

  2. The upstream endpoints IGNORE any page/size query params and always return
     the entire list (thousands of rows). So pagination is done client-side here
     via `paginate`.

`classify` tags each item with a coarse category (IPO_LISTING, BONUS_LISTING,
PRICE_ADJUSTMENT, ...) using keyword rules over the title + body.
"""

import html
import re
from html.parser import HTMLParser


# --------------------------------------------------------------------------- #
# HTML -> plain text
# --------------------------------------------------------------------------- #
class _TextExtractor(HTMLParser):
    """Collect only the text nodes of an HTML fragment, dropping all markup."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._parts = []

    def handle_data(self, data):
        self._parts.append(data)

    def get_text(self):
        return "".join(self._parts)


_WS_RE = re.compile(r"\s+")


def strip_html(value):
    """Turn an HTML fragment (or None) into clean, single-spaced plain text."""
    if not value:
        return ""
    parser = _TextExtractor()
    parser.feed(value)
    # convert_charrefs already decoded entities; unescape is a cheap safety net.
    text = html.unescape(parser.get_text())
    text = text.replace("\xa0", " ")  # &nbsp; -> normal space
    return _WS_RE.sub(" ", text).strip()


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #
# Ordered: the FIRST matching rule wins, so list more specific rules before
# more general ones (e.g. PRICE_ADJUSTMENT before BONUS_LISTING, because price
# adjustment notices mention "bonus shares" in passing).
_CATEGORY_RULES = [
    ("PRICE_ADJUSTMENT",    ("price adjusted", "adjusted price")),
    ("PROMOTER_CONVERSION", ("conversion of promoter", "promoter share", "promoter shares")),
    ("IPO_LISTING",         ("listing ipo", "ipo share")),
    ("FPO_LISTING",         ("fpo",)),
    ("RIGHT_SHARE",         ("right share", "right shares", "हकप्रद")),
    ("BONUS_LISTING",       ("bonus share", "bonus shares")),
    ("PREFERENCE_SHARE",    ("preference share", "अग्राधिकार")),
    ("DEBENTURE",           ("debenture", "ऋणपत्र")),
    ("BOOK_CLOSE",          ("book close", "book closure")),
    ("BOOK_BUILDING",       ("book building", "बुक बिल्डिङ", "बुक बिल्डिङ्ग")),
    ("AGM",                 ("agm", "annual general meeting", "वार्षिक साधारण")),
    ("SGM",                 ("sgm", "special general meeting", "विशेष साधारण")),
    ("DIVIDEND",            ("dividend", "लाभांश")),
    ("AUCTION",             ("auction", "लिलाम")),
    ("MERGER_ACQUISITION",  ("merger", "acquisition")),
    ("SUSPENSION",          ("suspend", "suspension")),
    ("RESUMPTION",          ("resume trading", "resumption")),
    ("ANNUAL_FEE",          ("annual fee", "वार्षिक शुल्क")),
    ("QII",                 ("qii", "qualified institutional")),
]

DEFAULT_CATEGORY = "GENERAL"


def classify(title, body=""):
    """Return a coarse category for a news item based on its title and body."""
    text = f"{title or ''} {body or ''}".lower()
    for category, keywords in _CATEGORY_RULES:
        if any(kw in text for kw in keywords):
            return category
    return DEFAULT_CATEGORY


def list_categories():
    """The full taxonomy, for documentation / the /NewsCategories endpoint."""
    return [name for name, _ in _CATEGORY_RULES] + [DEFAULT_CATEGORY]


def _raw_category(item):
    """Classify straight off the raw payload (keywords survive in the HTML).

    Used for filtering the *whole* list cheaply, so we only HTML-strip the page
    slice we actually return.
    """
    title = item.get("messageTitle") or item.get("newsHeadline") or ""
    body = item.get("messageBody") or item.get("newsBody") or ""
    return classify(title, body)


# --------------------------------------------------------------------------- #
# Per-item cleaners
# --------------------------------------------------------------------------- #
def clean_news_alert(item):
    """Normalize one news-and-alerts row into a clean, flat dict."""
    title = (item.get("messageTitle") or "").strip()
    body = strip_html(item.get("messageBody"))
    file_path = item.get("filePath")
    return {
        "id": item.get("id"),
        "title": title,
        "body": body,
        "category": classify(title, body),
        "publishedAt": item.get("addedDate"),
        "expiryDate": item.get("expiryDate"),
        "filePath": file_path,
        "hasAttachment": bool(file_path),
        "encryptedId": item.get("encryptedId"),
    }


def clean_disclosure(item):
    """Normalize one company-news (corporate disclosure) row into a clean dict."""
    title = (item.get("newsHeadline") or "").strip()
    body = strip_html(item.get("newsBody"))
    file_path = item.get("filePath")
    return {
        "id": item.get("id"),
        "symbol": item.get("symbol"),
        "companyName": item.get("companyName") or item.get("securityName"),
        "title": title,
        "body": body,
        "category": classify(title, body),
        "boardMeetingDate": item.get("boardMeetingDate"),
        "publishedAt": item.get("publishedDate") or item.get("approvedDate"),
        "filePath": file_path,
        "hasAttachment": bool(file_path),
    }


# --------------------------------------------------------------------------- #
# Pagination
# --------------------------------------------------------------------------- #
def paginate(items, page, size, cleaner, category=None):
    """Filter (optional) + paginate a full list, cleaning only the page slice.

    Returns a Spring-style envelope so clients can drive a pager without having
    to count the (very large) full list themselves.
    """
    if not isinstance(items, list):
        items = []

    if category:
        wanted = category.strip().upper()
        items = [it for it in items if _raw_category(it) == wanted]

    total_items = len(items)
    total_pages = (total_items + size - 1) // size if size else 0

    start = page * size
    content = [cleaner(it) for it in items[start:start + size]]

    return {
        "page": page,
        "size": size,
        "totalItems": total_items,
        "totalPages": total_pages,
        "isFirst": page == 0,
        "isLast": page >= total_pages - 1,
        "content": content,
    }
