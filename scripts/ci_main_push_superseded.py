# why: standard library only and Python 3.9 syntax, so the gate runs on the runner's own python3.
from __future__ import annotations

import logging

from scripts.ci_bookkeeping_api import GateClient, GateContext, compare
from scripts.ci_bookkeeping_chain import Decision

RULE_SUPERSEDED = "main-push-superseded"
SUPERSEDED_SKIP_RULES = (RULE_SUPERSEDED,)
MAIN_TIP_REF = "git/ref/heads/main"

logger = logging.getLogger(__name__)


def main_tip(client: GateClient) -> str:
    target = client.get_json(MAIN_TIP_REF).get("object")
    sha = target.get("sha") if isinstance(target, dict) else None
    if not isinstance(sha, str) or not sha:
        raise ValueError("the ref answer names no commit")
    return sha


# why: back-to-back merges push nested trees, so an ancestor of the tip relies on the tip's push run, which tests more.
# why: a [skip ci] tip has no such run; the daily schedule run, which the gate never skips, is the backstop.
def superseded_check(context: GateContext, client: GateClient) -> Decision | None:
    try:
        tip = main_tip(client)
        if tip == context.sha:
            return None
        comparison = compare(client, context.sha, tip)
    except Exception as error:
        # why: any doubt keeps the existing rules, which decide on their own reads.
        # why: an error's text may quote an API answer, so only its class name reaches the log.
        logger.warning("main-push supersede check failed with %s; the existing gate rules decide", type(error).__name__)
        return None
    if comparison.status != "ahead":
        return None
    return Decision(True, RULE_SUPERSEDED, f"pushed {context.sha[:12]} superseded by tip {tip[:12]}")
