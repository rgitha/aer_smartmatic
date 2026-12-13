"""Constants for the Aer Smart Matic integration."""

DOMAIN = "aer_smartmatic"

CONNECTION_TIMEOUT = 120

CONF_COMMAND_CHAR = "command_char"
CONF_REPLY_CHAR = "reply_char"
# Whether the device keeps time (found at setup; entries from before are
# taken to). Without a clock it has no schedules.
CONF_HAS_CLOCK = "has_clock"

# Updated last: how recent the last status read is, in steps, from the
# oldest. A read is due 10 minutes after the last one but only starts at the
# next minute's check, and a poll can be held back a little, so the first
# step allows 12 minutes; otherwise the value would flip at every read.
UPDATED_LAST_WITHIN = "within_10_minutes"
# For a minute after a read someone asked for (Update status), as feedback
# that it happened. Not after background reads: those would change the value
# twice each time, an Activity entry each.
UPDATED_LAST_JUST_NOW = "just_now"
UPDATED_LAST_JUST_NOW_FOR = 60
UPDATED_LAST_STEPS: tuple[tuple[int, str], ...] = (
    (24 * 3600, "over_day"),
    (3600, "over_hour"),
    (12 * 60, "over_10_minutes"),
)
UPDATED_LAST_OPTIONS = [
    UPDATED_LAST_JUST_NOW, UPDATED_LAST_WITHIN, *(key for _, key in reversed(UPDATED_LAST_STEPS)),
]
