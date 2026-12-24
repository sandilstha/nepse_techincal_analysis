"""Finished calculations kept in SQL (table ``computed_result``), shared by every server.

One row per result, so only the latest version is kept. ``stamp`` is a hash of the code
version and the state of the source tables when the result was calculated: if either
moves, ``load`` returns None and the caller calculates again. Both functions are
best-effort - without the table the desks are only slower, never broken.
"""
import hashlib
import json
import logging

from django.db import DatabaseError, transaction

logger = logging.getLogger(__name__)


def stamp(*parts):
    return hashlib.md5("|".join(str(p) for p in parts).encode()).hexdigest()


def load(key, want):
    from core_analysis.models import ComputedResult
    try:
        raw = ComputedResult.objects.filter(key=key, stamp=want).values_list("payload", flat=True).first()
        return json.loads(raw) if raw else None
    except (DatabaseError, ValueError):
        logger.warning("Saved result %s could not be read", key, exc_info=True)
        return None


def save(key, want, payload, data_date=None):
    from core_analysis.models import ComputedResult
    try:
        with transaction.atomic():
            ComputedResult.objects.update_or_create(key=key, defaults={
                "stamp": want, "data_date": data_date,
                "payload": json.dumps(payload, separators=(",", ":"), ensure_ascii=False)})
        return True
    except (DatabaseError, TypeError):
        logger.warning("Saved result %s could not be written", key, exc_info=True)
        return False
