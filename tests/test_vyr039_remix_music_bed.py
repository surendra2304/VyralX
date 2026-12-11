"""The retired narrator-first remix entry point must fail closed."""
from __future__ import annotations

import pytest

from app.services import remix_flow as rf


def test_legacy_narrated_remix_producer_is_disabled():
    with pytest.raises(RuntimeError, match="Narrated remix production is disabled"):
        rf.produce_remix_short(None, "unused", title="unused", lane="unused")
