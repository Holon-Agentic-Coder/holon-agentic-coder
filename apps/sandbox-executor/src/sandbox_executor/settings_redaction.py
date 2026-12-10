import re

SETTINGS_REDACTION = "<redacted>"
_SETTINGS_FLAG = "--settings"
_SETTINGS_VALUE_RE = re.compile(r"""(--settings(?:=|\s+))(?:'[^']*'|"(?:\\.|[^"\\])*"|\S+)""")


# why: the settings JSON can carry credentials, so no part of a `--settings` value may reach an echo.
def _redact_settings_values(args: list[str]) -> list[str]:
    out: list[str] = []
    mask_next = False
    for arg in args:
        if mask_next:
            out.append(SETTINGS_REDACTION)
            mask_next = False
        elif arg == _SETTINGS_FLAG:
            out.append(arg)
            mask_next = True
        else:
            out.append(_SETTINGS_VALUE_RE.sub(lambda m: f"{m.group(1)}{SETTINGS_REDACTION}", arg))
    return out
