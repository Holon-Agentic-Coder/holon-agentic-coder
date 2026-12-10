from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass

logger = logging.getLogger(__name__)

ENV_SCOPED_REVIEW_MAX_LINES = "HOLON_SCOPED_REVIEW_MAX_LINES"
ENV_SCOPED_REVIEW_CONTEXT_BYTES = "HOLON_SCOPED_REVIEW_CONTEXT_BYTES"
DEFAULT_SCOPED_REVIEW_MAX_LINES = 400
DEFAULT_SCOPED_REVIEW_CONTEXT_BYTES = 40000
MIN_SCOPED_REVIEW_CONTEXT_BYTES = 1000


@dataclass(frozen=True)
class IntSetting:
    env_name: str
    default: int
    minimum: int

    def read(self, env: Mapping[str, str] | None = None) -> int:
        raw = (os.environ if env is None else env).get(self.env_name)
        if raw is None or not str(raw).strip():
            return self.default
        try:
            value = int(str(raw).strip())
        except ValueError:
            value = None
        # why: an invalid or unsafe operator value falls back to the safe default instead of failing the review.
        if value is None or value < self.minimum:
            logger.warning(
                "Ignoring %s: '%s' is not an integer of at least %d; keeping %d.",
                self.env_name,
                raw,
                self.minimum,
                self.default,
            )
            return self.default
        return value


SCOPED_REVIEW_MAX_LINES = IntSetting(ENV_SCOPED_REVIEW_MAX_LINES, DEFAULT_SCOPED_REVIEW_MAX_LINES, 0)
SCOPED_REVIEW_CONTEXT_BYTES = IntSetting(
    ENV_SCOPED_REVIEW_CONTEXT_BYTES, DEFAULT_SCOPED_REVIEW_CONTEXT_BYTES, MIN_SCOPED_REVIEW_CONTEXT_BYTES
)
