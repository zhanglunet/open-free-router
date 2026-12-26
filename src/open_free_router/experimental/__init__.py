"""Not wired into the program. Nothing outside this package may import it.

Each module here is an idea worth keeping whose implementation is not ready.
Delete whatever is still unwired by 2027-03-31.

- ``quota_ledger`` / ``quota_ledger_store``: local request and token counting for
  upstreams that do not report quota. Before wiring: the clock is frozen at
  construction, so windows never roll; a fresh ``observed_header`` limit does not
  replace an older one, so it goes stale after 30 minutes; ``mark_counter_lost``
  only marks the ``rpm`` key, so a slot with only a daily limit is still let through.
- ``sticky_sessions``: keep one conversation on one model for 30 minutes. Before
  wiring: ``now`` is set by the caller and never advances by itself, and which
  clients send a usable session ID has not been checked.
"""
