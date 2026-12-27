"""Coverage rules specific to the consolidated institutional plan."""

# Each of these activities covers the same 18 residentials across proposals.
# 1.a.8 has its own six-residential frequency and retains contractual proration.
SHARED_RECRUITMENT_CODES = frozenset({"1.a.1", "2.b.1", "3.c.1", "3.c.9", "3.c.19", "4.d.1"})
