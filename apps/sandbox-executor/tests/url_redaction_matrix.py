import json

from sandbox_executor.preflight import PreflightResult, PreflightStatus

# why: the matrix runs thousands of cases per slice, so its shared inputs are built once and never mutated
DOCTOR_PROBE = PreflightResult(
    status=PreflightStatus.OK, agent="pi-agent", model="m", image="img", exit_code=0, output_excerpt="", hint=""
)

# why: tight limits make one response drive every #94 doctor line, including both envelope warnings
HEALTH_TIGHT = {
    "prefill_cache": {"enabled": True, "entries": 1, "memory_bytes": 5},
    "memory": {"used_bytes": 1},
    "effective_defaults": {"max_output_tokens": 1, "max_prompt_tokens": 1},
}
HEALTH_TIGHT_BYTES = json.dumps(HEALTH_TIGHT).encode()

# why: each doctor run gets its own namespace of these, so an attribute it sets cannot reach the next matrix case
DOCTOR_ARGS = {"agent": "antigravity-agent", "model": "gemini-3.8-flash-medium", "timeout": None}


def probe_stand_in(*_args, **_kwargs) -> PreflightResult:
    return DOCTOR_PROBE
