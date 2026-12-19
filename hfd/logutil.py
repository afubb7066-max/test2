# -*- coding: utf-8 -*-
"""Qt-independent structured log helpers."""

from __future__ import annotations


def log_matches(record: dict, query: str) -> bool:
    """Return whether a record matches the visible log filter."""
    if not query:
        return True
    haystack = " ".join(str(record.get(key, "")) for key in
                        ("message", "level", "path", "host", "reason")).lower()
    return query.lower() in haystack
