from __future__ import annotations

import json
import logging
import os

logger = logging.getLogger(__name__)


def _read_ev_config_values(ev_config_path: str, default_lambda: float, default_mu: float) -> tuple[float, float] | None:
    try:
        with open(ev_config_path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        return float(data.get("lambda", default_lambda)), float(data.get("mu", default_mu))
    except (OSError, ValueError, TypeError, KeyError) as e:
        logger.debug("Failed loading ev_config.json: %s", e)
        return None


def load_metrics_physics(target_worktree: str = ".") -> tuple[float, float]:
    default_lambda = 0.3
    default_mu = 0.5
    ev_config_path = os.path.join(target_worktree, "holon-config/metrics/ev_config.json")
    if not os.path.exists(ev_config_path):
        return default_lambda, default_mu
    parsed = _read_ev_config_values(ev_config_path, default_lambda, default_mu)
    if parsed is None:
        return default_lambda, default_mu
    l_val, m_val = parsed
    if 0 < l_val <= 1.0:
        default_lambda = l_val
    if 0 < m_val <= 1.0:
        default_mu = m_val
    return default_lambda, default_mu
