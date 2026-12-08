"""Settings. Every timer and threshold is configuration (proposals to confirm with the client)."""
from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from typing import Literal

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+psycopg://setuhaul:setuhaul@localhost:5433/setuhaul"
    test_database_url: str = "postgresql+psycopg://setuhaul:setuhaul@localhost:5433/setuhaul_test"
    sqlite_snapshot_path: str = "SetuHaul_Data_Package/setuhaul_freight_operations.db"

    # Tracing exporter: "none", "console" or "otlp". Tests use an in-memory exporter instead.
    otel_exporter: str = "none"

    # Connection pool (sized so ~50 concurrent connections do not queue).
    db_pool_size: int = 10
    db_max_overflow: int = 60
    db_pool_pre_ping: bool = True

    # Proposed defaults (minutes unless the name says otherwise).
    hold_ttl_min: int = 10
    # Total life of a hold since creation, in seconds. The TTL restarts when the driver is told (bug 5) but never
    # past this. None or 0 = hold_ttl_min + 5 minutes.
    hold_max_total_seconds: int | None = None
    request_overdue_min: int = 30
    ops_read_statement_timeout_ms: int = 8000  # server-side cap for ops queue reads (0 = off)
    waitlist_offer_min: int = 3
    arrive_by_buffer_min: int = 10
    cancel_token_min: int = 5
    pickup_overdue_min: int = 30
    pickup_conflict_min: int = 30
    reschedule_notice_min: int = 60
    max_moves_per_booking_per_day: int = 1
    yard_wait_alert_min: int = 30
    unload_overrun_min: int = 15
    gate_out_missing_min: int = 30
    driver_report_unrecorded_min: int = 10
    driver_staff_gap_min: int = 15
    undo_window_min: int = 2
    tracking_link_expiry_days: int = 7
    # --- B13 (customer tracking portal) --- proposals, all configuration
    # HMAC key for stored tracking ids. Set it from the environment in production; while it is still the default the
    # key is derived from `session_secret` instead (portal/tracking.py).
    tracking_id_secret: str = "dev-only-tracking-secret"
    # Key for the encrypted copy of the current handover code / tracking id that ops can view again (auth/secretbox.py,
    # Fernet = AES-128-CBC + HMAC-SHA256). Any string; the real key is derived from it. Empty: derived from
    # `session_secret` instead. Changing it makes stored ciphertexts unreadable ("regenerate to view").
    secret_box_key: str = ""
    # Counted lookups per client per minute on "Track your order" (the (N+1)th gets 429).
    tracking_lookup_rate_per_min: int = 10
    # The journey screen re-reads itself this often (seconds).
    portal_refresh_s: int = 60
    max_options_shown: int = 3

    # --- B3 (feasibility + ETA) ---
    # Q1: "START_WINDOW" = unload may run past slot end (warning); "WITHIN_SLOT" = must fit (hard).
    unload_fit_mode: Literal["START_WINDOW", "WITHIN_SLOT"] = "WITHIN_SLOT"  # B4.1: user answer to Q1
    # Q2: half-width of the ETA range per confidence level (minutes).
    eta_uncertainty_min_high: int = 0
    eta_uncertainty_min_medium: int = 15
    eta_uncertainty_min_low: int = 30

    # --- B4 (capacity core) ---
    # Default span of a window search when the caller gives no upper bound.
    search_horizon_min: int = 24 * 60
    # Concurrency integrity test: repetitions (the Phase 1 gate runs 100; set INTEGRITY_TEST_REPETITIONS=100)
    # and parallel callers per repetition.
    integrity_test_repetitions: int = 3
    integrity_test_parallel: int = 50

    # --- B4.1 (multi-slot runs, slot size) ---
    # Unloading must finish this long before the booked time ends (a run holds unload + buffer).
    dock_turnover_buffer_min: int = 5
    # Slot size used when GENERATING slots (15 / 30 / 60); per-facility override below. The seeded day keeps
    # its supplied 60 / 90-minute slots.
    slot_minutes_default: int = 15
    slot_minutes_by_facility: dict[str, int] = {}
    # Most consecutive base slots one booking may take (8 x 15 min = 120 min). Applies per run of base slots on
    # the facility grid (so also 8 of the seeded 60-minute slots). A longer load is infeasible: RUN_EXCEEDS_MAX_SLOTS.
    max_run_slots: int = 8  # env MAX_RUN_SLOTS
    # Most base slots one driver may have in active claims (HELD / REQUESTED / CONFIRMED / IN_PROGRESS) on one
    # facility-local day, across all their shipments. 0 or None = off. Refusal: DRIVER_DAILY_SLOTS_EXCEEDED.
    driver_daily_slot_cap: int | None = 8  # env DRIVER_DAILY_SLOT_CAP
    # Slot ranking score (after fit tier): wait_slots * w_wait + dock misuse penalties + idle_slots * w_idle.
    # A load that does not need refrigeration on a refrigerated / REEFER dock, or does not need HEAVY on a HEAVY dock.
    rank_w_wait: float = 1.0  # per slot of waiting past the earliest feasible start
    rank_w_idle: float = 0.1  # per idle slot at the end of the run
    rank_reefer_misuse_penalty: float = 6.0
    rank_heavy_misuse_penalty: float = 8.0
    # A hold that cannot lock a whole run only because rivals hold row locks backs off and retries this often
    # (jittered, backoff_ms x attempt) before it counts the run as taken.
    hold_lock_retries: int = 6
    hold_lock_backoff_ms: int = 8
    hold_lock_max_total_ms: int = 200  # cap on the summed backoff sleep of ONE hold

    # --- B7 (ops console backend) ---
    # Session cookie signing secret. MUST be set in .env / environment for real use; the default is only a
    # development placeholder that the app refuses outside tests when `app_env` is "production".
    session_secret: str = "dev-only-change-me"
    app_env: str = "development"
    session_max_age_min: int = 8 * 60
    password_scrypt_n: int = 2**14
    # Gate and docks screen: "Expected" shows confirmed bookings due within this many minutes.
    expected_horizon_min: int = 120
    # Console refresh polling (B7b).
    console_poll_seconds: int = 15
    # Sign-in throttle: this many failed attempts per username + client IP inside the window locks that pair out.
    login_max_failures: int = 5
    login_lockout_window_min: int = 15
    # Unbooked-truck escalations (E11) per facility per facility-local day before new ones fold into one.
    unexpected_trucks_per_day_max: int = 20

    # --- B5 (sweeper, waiting list) ---
    # Seconds between sweeps of `python -m setuhaul.cli sweeper`.
    sweeper_interval_s: int = 30
    # Most items one job takes per sweep (the rest wait for the next sweep).
    sweeper_batch_limit: int = 500
    # BOOKING_UNFIT re-checks every open booking: run it on every n-th sweep only (1 = every sweep).
    booking_unfit_every_n_sweeps: int = 10

    # --- B6 (scheduling, priority reschedule) ---
    # Lowest priority of a load that may displace another booking (CLAUDE.md: priority reschedule is for
    # HIGH / CRITICAL loads). Other B6 thresholds reuse reschedule_notice_min and max_moves_per_booking_per_day.
    priority_reschedule_min_priority: Literal["LOW", "NORMAL", "HIGH", "CRITICAL"] = "HIGH"

    # --- B8 (agent tools) --- proposals for the client, all configuration
    # What counts as an explicit YES for a cancel (whole message, trimmed, trailing punctuation ignored, case-insensitive).
    # Adding "haan" etc. is a config change.
    explicit_yes_tokens: list[str] = ["yes"]
    # Order references a driver may report at pickup: letters, digits and . _ / - ; 3..64 characters.
    order_reference_pattern: str = r"^[A-Za-z0-9][A-Za-z0-9._/\-]{2,63}$"
    # A driver-declared delay (or an ETA that far ahead) above this is refused as implausible.
    max_delay_minutes: int = 12 * 60
    # Free note stored on a driver ETA update (never copied to usage events).
    eta_note_max_chars: int = 200
    # A reported facility time may be at most this far in the future (clock skew on the phone).
    driver_report_future_tolerance_min: int = 5
    # A driver-declared ETA earlier than now minus this is refused (a truck on the road cannot arrive in the past).
    eta_past_tolerance_min: int = 30
    # A cancelled load stays visible in the driver's context for this long after its last change.
    recently_cancelled_hours: int = 48
    # Keys the agent may put in an escalation's structured facts (values are short tokens, never free text).
    escalation_fact_keys: list[str] = [
        "reason_code", "delay_minutes", "declared_eta_ts", "breakdown_fixed", "driver_asked_for_person",
        "objection_to_move", "conflicting_field", "facility_close_passed", "after_hours",
    ]
    escalation_max_options_tried: int = 10

    # --- B14a (request tracing + cost) --- proposals for the client, all configuration
    # Span exporters, several may be active: "db" (trace_spans), "otlp" (collector / X-Ray via ADOT), "console", "none".
    trace_exporters: list[str] = ["db"]
    otlp_endpoint: str | None = None  # None: the OTel default / OTEL_EXPORTER_OTLP_* environment variables
    trace_db_batch: bool = True  # BatchSpanProcessor for the DB exporter (tests export synchronously instead)
    trace_retention_days: int = 30
    usage_retention_months: int = 13
    trace_retention_every_n_sweeps: int = 120  # the prune job runs on every n-th sweep only
    slow_request_ms: int = 1000
    trace_recent_errors_limit: int = 50
    # Roles that may read /api/ops/traces and /api/ops/costs (the screens in B14b use the same setting).
    trace_cost_roles: list[str] = ["OPS_LEAD"]
    # Facility-local days need a zone for usage with no facility (platform-wide usage).
    default_timezone: str = "Asia/Kolkata"
    # Units that are counted but never priced (they are not "unpriced" in the data-quality figure).
    # Usage units that count as cost on the Costs screen / budget alerts (infra comes from the INFRA_MONTH bill).
    cost_units: list[str] = ["LLM_INPUT_TOKENS", "LLM_OUTPUT_TOKENS"]
    unpriced_ok_units: list[str] = ["OPS_MINUTES", "tool_call", "graph_run", "graph_node", "guard_block", "gate_tap", "portal_view"]
    # Budget alerts: None = off. Amounts are in the price book's currency.
    budget_daily_llm: Decimal | None = None
    budget_cost_per_order: Decimal | None = None
    # A fulfilment case with no ending after this long is flagged as ageing (display only).
    case_ageing_min: int = 60
    # Effectiveness metrics (proposals): booking requests slower than this count as slow; arrival is on time when the
    # gate-in is at most this late after the confirmed window start (early is on time); yard wait over
    # `yard_wait_alert_min` is detention.
    time_to_confirm_threshold_min: int = 30
    on_time_grace_min: int = 15
    # Fulfilment case "driver exception": starts at the first of these audit actions for a shipment, ends at the first
    # of the end actions after it.
    exception_start_actions: list[str] = ["ETA_DECLARED"]
    exception_end_actions: list[str] = ["BOOKING_CONFIRMED", "BOOKING_MOVED", "ESCALATION_RESOLVED"]
    # Spans of these components with outcome BLOCKED are guard blocks; spans graph.run are graph runs.
    guard_components: list[str] = ["tool_guard", "output_guard"]

    # --- B9 (chatbot graph + LLM adapter) --- model ids and keys come from the environment, never from code
    llm_provider: Literal["openrouter", "bedrock", "fake", "loadfake"] = "openrouter"
    llm_model_id: str | None = None  # LLM_MODEL_ID: the model the chatbot runs on
    llm_eval_model_ids: list[str] = []  # LLM_EVAL_MODEL_IDS (JSON list), the models the scenario evals compare
    openrouter_api_key: SecretStr | None = None  # OPENROUTER_API_KEY; never logged
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    llm_timeout_s: float = 30.0
    llm_max_retries: int = 2
    llm_retry_backoff_s: float = 0.5
    llm_max_output_tokens: int = 700
    llm_temperature: float = 0.0
    bedrock_region: str | None = None  # None: the AWS default chain (AWS_REGION / profile)
    bedrock_guardrail_id: str | None = None
    bedrock_guardrail_version: str = "DRAFT"
    agent_history_messages: int = 40  # messages of this thread sent to the LLM
    agent_max_tool_calls_per_turn: int = 8
    agent_max_parallel_tool_calls: int = 4  # tool calls accepted from ONE LLM reply; the rest are refused
    agent_max_iterations: int = 8  # LLM calls per driver message
    agent_output_guard_retries: int = 1  # blocked replies sent back to the LLM before escalating
    agent_input_max_chars: int = 1000
    agent_option_max_age_min: int = 15  # a shown window older than this must be searched again before a hold
    agent_safety_words: list[str] = [
        "accident", "injured", "injury", "ambulance", "fire", "crash", "hijack", "robbery", "robbed", "police",
        "emergency", "medical", "threat", "kidnap", "attack",
    ]
    # The driver asks for a human (incl. the "Talk to ops" quick action): code escalates E10, the LLM is not asked.
    agent_human_request_phrases: list[str] = [
        "talk to a person", "speak to a person", "talk to someone", "speak to someone", "talk to ops", "speak to ops",
        "talk to a human", "speak to a human", "real person", "person from ops", "call me", "human agent",
    ]
    agent_reply_input_too_long: str ="That message is too long for me. Please send it again in a few short lines."
    agent_reply_escalated: str = ("I've passed this to the SetuHaul ops team with everything you told me. "
                                  "They will contact you shortly.")
    agent_reply_escalation_failed: str = ("I could not pass this on automatically. Please call the SetuHaul ops "
                                          "desk so they can help you.")

    # --- B10 (driver channel) --- proposals for the client, all configuration
    driver_msg_rate_per_min: int = 10  # driver messages accepted per minute (counted in message_intake)
    thread_lock_wait_s: float = 30.0  # longest a message waits for the earlier messages of its thread
    thread_lock_poll_ms: int = 25
    # Per-conversation lease (chat_turn_leases): no DB connection is held while a turn runs. The TTL only matters after a
    # crash (a live turn renews every TTL/3); it should still exceed the slowest LLM call. Wait/poll are the runner's own.
    chat_turn_lease_seconds: float = 180.0
    chat_turn_wait_seconds: float = 30.0
    chat_turn_poll_ms: int = 25
    api_overloaded_retry_after_s: int = 5  # Retry-After on the 503 the API sends when the DB pool is exhausted
    intake_stale_s: int = 120  # an unfinished intake row older than this no longer blocks later messages
    max_driver_message_chars: int = 2000  # hard cap at intake (the graph has its own, lower, reading limit)
    driver_poll_seconds: int = 10
    driver_session_max_age_min: int = 12 * 60
    handover_code_digits: int = 6
    handover_code_max_attempts: int = 5  # failed sign-ins per (client, truck) inside the window
    handover_client_max_attempts: int = 20  # failed sign-ins per client over all trucks inside the window
    handover_shipment_max_attempts: int = 40  # failures on one code from all clients; blocks only clients that already failed on that truck
    handover_max_candidates: int = 3  # PBKDF2 checks per unauthenticated sign-in (always this many, so timing is flat)
    handover_code_lockout_window_min: int = 15
    handover_code_grace_min: int = 120  # the code works until gate-out + this (proposed; confirm with the client)
    handover_hash_iterations: int = 100_000
    driver_reply_failed: str = "Sorry, I could not process that message. Please send it again."
    driver_reply_busy: str = "The chat is busy right now. Please send your message again in a moment."
    driver_reply_takeover: str = "A person from the SetuHaul ops team is handling this chat and will reply here."
    ops_message_max_chars: int = 1000
    driver_quick_actions: dict[str, str] = {
        "delay": "I am running late.", "reschedule": "I would like to reschedule my slot.",
        "cancel": "I want to cancel my booking.", "facility": "I have reached the facility.",
        "ops": "I want to talk to a person from ops."}

    # --- B11 (notifications, minimal) --- proposals for the client, all configuration
    notify_backoff_s: list[int] = [30, 120, 600]  # wait after the 1st, 2nd, 3rd ... failed delivery (last value repeats)
    notify_max_attempts: int = 4  # failed passes before the outbox row is DEAD and escalation E7 is raised
    notify_batch_size: int = 100  # outbox rows one relay pass takes
    relay_interval_s: int = 5  # seconds between relay passes of `python -m setuhaul.cli relay`

    # --- B16 (api / static front end split) --- configuration, not constants
    # Which Python process this is: "all" (api + legacy pages) or "api". The static web server is Caddy, not Python,
    # and has no role here at all.
    app_role: Literal["all", "api"] = "all"
    # Legacy Jinja/HTMX pages (removed at merge step M6).
    legacy_html_enabled: bool = True
    # Swagger at /api/docs + /api/openapi.json: on in every environment (user decision); set false to hide it.
    api_docs_enabled: bool = True
    # Exact browser origins (scheme://host[:port]) allowed to call the api from another origin. "*" is refused.
    cors_allowed_origins: list[str] = []
    # Cross-origin mode: cookies become SameSite=None; Secure (needs HTTPS).
    cookie_cross_site: bool = False
    # Client IP / scheme come from X-Forwarded-* only when the socket peer is in FORWARDED_ALLOW_IPS (uvicorn >= 0.54
    # applies it, CIDR ranges included, before the app runs); nothing in the app trusts those headers itself.

    @property
    def docs_enabled(self) -> bool:
        return self.api_docs_enabled

    @field_validator("cors_allowed_origins")
    @classmethod
    def _origins_ok(cls, v: list[str]) -> list[str]:
        import re
        for o in v:
            if o == "*" or not re.fullmatch(r"https?://[A-Za-z0-9.-]+(:\d{1,5})?", o):
                raise ValueError(f"cors_allowed_origins: {o!r} is not an exact origin (scheme://host[:port])")
        return v

    @field_validator("slot_minutes_default")
    @classmethod
    def _slot_default_ok(cls, v: int) -> int:
        if v not in (15, 30, 60):
            raise ValueError("slot_minutes_default must be 15, 30 or 60")
        return v

    @field_validator("slot_minutes_by_facility")
    @classmethod
    def _slot_map_ok(cls, v: dict[str, int]) -> dict[str, int]:
        if any(m not in (15, 30, 60) for m in v.values()):
            raise ValueError("slot_minutes_by_facility values must be 15, 30 or 60")
        return v

    def slot_minutes_for(self, facility_id: str) -> int:
        return self.slot_minutes_by_facility.get(facility_id, self.slot_minutes_default)


@lru_cache
def get_settings() -> Settings:
    return Settings()
