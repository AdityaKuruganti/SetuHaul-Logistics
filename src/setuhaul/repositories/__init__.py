"""Thin Core repositories for the B1 tables: insert / get / list only. No booking rules (those are B4)."""
from setuhaul.repositories.base import Repository

order_checks = Repository("order_checks")
pickup_events = Repository("pickup_events")
facility_events = Repository("facility_events")
driver_facility_reports = Repository("driver_facility_reports")
customer_accounts = Repository("customer_accounts")
customer_users = Repository("customer_users")
usage_events = Repository("usage_events")
price_book = Repository("price_book")
capacity_claims = Repository("capacity_claims")
waitlist_entries = Repository("waitlist_entries")
escalations = Repository("escalations")
outbox = Repository("outbox")
audit_log = Repository("audit_log")

__all__ = [
    "Repository", "order_checks", "pickup_events", "facility_events", "driver_facility_reports",
    "customer_accounts", "customer_users", "usage_events", "price_book", "capacity_claims",
    "waitlist_entries", "escalations", "outbox", "audit_log",
]
