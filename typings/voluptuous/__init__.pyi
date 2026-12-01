# Typing-only view of voluptuous as probatio.
#
# Home Assistant 2026.10 replaced voluptuous with probatio: its flow and service
# APIs are typed against probatio schemas, and homeassistant/__init__.py calls
# probatio.compat.install_as_voluptuous(), so `import voluptuous` already
# resolves to probatio at runtime. mypy still reads the real voluptuous package
# installed for annotatedyaml and hass-nabucasa, and rejects every schema this
# integration hands to Home Assistant. This stub tells mypy what runtime does.
# Nothing imports it at runtime; HA releases before 2026.10 keep real voluptuous.
from probatio import (
    All as All,
    Any as Any,
    Coerce as Coerce,
    ExactSequence as ExactSequence,
    In as In,
    Invalid as Invalid,
    Length as Length,
    Match as Match,
    Optional as Optional,
    Range as Range,
    Required as Required,
    Schema as Schema,
)
