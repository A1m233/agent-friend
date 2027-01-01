"""Disposable durable business projections; session JSONL remains authoritative."""

from .execution import SegmentLocation
from .index import BusinessIndex

__all__ = ["BusinessIndex", "SegmentLocation"]
