"""B10: the driver channel. Intake (dedupe, rate limit, one-at-a-time per thread) and the orchestrator (which thread a
message belongs to). Neither contains any booking logic: they only route a message to the B9 graph."""
from setuhaul.channel.intake import IntakeResult, submit
from setuhaul.channel.orchestrator import resolve_thread

__all__ = ["IntakeResult", "resolve_thread", "submit"]
