"""B4.1: multi-slot bookings ("runs").

A booking is a group of k >= 1 consecutive base slots on ONE dock, one `capacity_claims` row per slot, all
sharing `booking_ref` (= the primary row's claim_id) and one status.

* capacity_claims.booking_ref uuid NOT NULL, run_index smallint NOT NULL, run_length smallint NOT NULL,
  CHECK (0 <= run_index < run_length), UNIQUE (booking_ref, run_index).
  Existing rows are backfilled as runs of length 1 (booking_ref = claim_id, run_index 0, run_length 1).
  Defaults (run_index 0, run_length 1, booking_ref = claim_id through a BEFORE INSERT trigger) keep plain
  single-slot inserts (the seed loader, B1 repositories) working unchanged; the capacity service always
  sets all three explicitly.
* ux_pending_claim_per_shipment / ux_booked_claim_per_shipment now apply to PRIMARY rows only
  (run_index = 0), so one booking per shipment still holds while a booking owns k rows.
* ux_active_claim_per_slot is unchanged: one active claim per slot, for every row of every run.
* Only the primary row carries appointment_id; the appointment's slot_id is the run's FIRST slot, so
  ux_claim_per_appointment and fk_claim_appointment_slot only ever see the primary row.

* appointment_slots: EXCLUDE (dock_id =, tstzrange(slot_start_ts, slot_end_ts) &&) so two slot rows of one dock
  can never overlap (runs rely on the grid being a clean partition of the day). Needs btree_gist (0002).

Downgrade REFUSES (raises) only while an ACTIVE multi-slot booking exists (HELD / REQUESTED / CONFIRMED /
IN_PROGRESS with run_length > 1): the old schema cannot represent it. Ended bookings (EXPIRED, RELEASED,
REJECTED, CANCELLED, COMPLETED, NO_SHOW) are history: their secondary rows are deleted and the primary row stays,
so the old one-row-per-booking shape is restored. Cancel or complete the active runs first.
"""
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

UPGRADE_SQL = [
    "ALTER TABLE capacity_claims ADD COLUMN booking_ref uuid",
    "ALTER TABLE capacity_claims ADD COLUMN run_index smallint NOT NULL DEFAULT 0",
    "ALTER TABLE capacity_claims ADD COLUMN run_length smallint NOT NULL DEFAULT 1",
    "UPDATE capacity_claims SET booking_ref = claim_id",
    "ALTER TABLE capacity_claims ALTER COLUMN booking_ref SET NOT NULL",
    """
CREATE FUNCTION capacity_claims_default_booking_ref() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.booking_ref IS NULL THEN
        NEW.booking_ref := NEW.claim_id;
    END IF;
    RETURN NEW;
END;
$$""",
    """
CREATE TRIGGER capacity_claims_booking_ref BEFORE INSERT ON capacity_claims
    FOR EACH ROW EXECUTE FUNCTION capacity_claims_default_booking_ref()""",
    "ALTER TABLE capacity_claims ADD CONSTRAINT ck_claim_run_bounds CHECK (run_index >= 0 AND run_index < run_length)",
    "ALTER TABLE capacity_claims ADD CONSTRAINT uq_claim_booking_run UNIQUE (booking_ref, run_index)",
    "DROP INDEX ux_pending_claim_per_shipment",
    "DROP INDEX ux_booked_claim_per_shipment",
    """
CREATE UNIQUE INDEX ux_pending_claim_per_shipment ON capacity_claims(shipment_id)
WHERE status IN ('HELD','REQUESTED') AND run_index = 0""",
    """
CREATE UNIQUE INDEX ux_booked_claim_per_shipment ON capacity_claims(shipment_id)
WHERE status IN ('CONFIRMED','IN_PROGRESS') AND run_index = 0""",
    "CREATE INDEX ix_capacity_claims_booking ON capacity_claims(booking_ref)",
    """
ALTER TABLE appointment_slots ADD CONSTRAINT ex_slot_no_overlap_per_dock
    EXCLUDE USING gist (dock_id WITH =, tstzrange(slot_start_ts, slot_end_ts) WITH &&)""",
]

DOWNGRADE_SQL = [
    """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM capacity_claims WHERE run_length > 1
               AND status IN ('HELD','REQUESTED','CONFIRMED','IN_PROGRESS')) THEN
        RAISE EXCEPTION 'cannot downgrade 0005: active multi-slot bookings exist (run_length > 1 and status HELD, REQUESTED, CONFIRMED or IN_PROGRESS); cancel or complete them first';
    END IF;
END;
$$""",
    "ALTER TABLE appointment_slots DROP CONSTRAINT ex_slot_no_overlap_per_dock",
    "DELETE FROM capacity_claims WHERE run_index > 0",  # only ended bookings can still have secondary rows here
    "DROP INDEX ix_capacity_claims_booking",
    "DROP INDEX ux_pending_claim_per_shipment",
    "DROP INDEX ux_booked_claim_per_shipment",
    """
CREATE UNIQUE INDEX ux_pending_claim_per_shipment ON capacity_claims(shipment_id)
WHERE status IN ('HELD','REQUESTED')""",
    """
CREATE UNIQUE INDEX ux_booked_claim_per_shipment ON capacity_claims(shipment_id)
WHERE status IN ('CONFIRMED','IN_PROGRESS')""",
    "ALTER TABLE capacity_claims DROP CONSTRAINT uq_claim_booking_run",
    "ALTER TABLE capacity_claims DROP CONSTRAINT ck_claim_run_bounds",
    "DROP TRIGGER capacity_claims_booking_ref ON capacity_claims",
    "DROP FUNCTION capacity_claims_default_booking_ref()",
    "ALTER TABLE capacity_claims DROP COLUMN run_length, DROP COLUMN run_index, DROP COLUMN booking_ref",
]


def upgrade() -> None:
    for stmt in UPGRADE_SQL:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DOWNGRADE_SQL:
        op.execute(stmt)
