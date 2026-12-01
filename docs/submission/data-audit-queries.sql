-- SetuHaul data audit. Run read-only against SetuHaul_Data_Package/setuhaul_freight_operations.db
-- (python docs/submission/run_data_audit.py). Each "-- [Qnn]" block is one query; results in data-audit-results.txt.
-- Timestamps are ISO text with +05:30 on every row (see Q20), so text comparison is safe.

-- [Q01] Slot straddles a dock outage but is still OPEN (SLOT-JAI-030 on D3: breakdown starts 09:15, slot 09:00-10:00)
select s.slot_id, s.dock_id, s.slot_start_ts, s.slot_end_ts, s.slot_status, e.dock_event_id, e.event_type, e.event_start_ts, e.event_end_ts
from appointment_slots s join dock_status_events e on e.dock_id = s.dock_id
 and s.slot_start_ts < coalesce(e.event_end_ts,'9999') and s.slot_end_ts > e.event_start_ts
where s.slot_status = 'OPEN' and e.event_type in ('BREAKDOWN','MAINTENANCE');

-- [Q02] Active bookings that overlap a dock outage or capacity reduction (appointment held on a broken or slowed dock)
select a.appointment_id, a.shipment_id, a.appointment_status, e.dock_event_id, e.event_type, sl.slot_start_ts, sl.slot_end_ts, e.event_start_ts, e.event_end_ts
from appointments a join appointment_slots sl using(slot_id)
 join dock_status_events e on e.dock_id = sl.dock_id and sl.slot_start_ts < coalesce(e.event_end_ts,'9999') and sl.slot_end_ts > e.event_start_ts
where a.appointment_status in ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS');

-- [Q03] Active bookings on a dock whose max weight is below the load (no constraint stops this)
select a.appointment_id, a.shipment_id, a.appointment_status, d.dock_code, d.max_vehicle_weight_kg, s.load_weight_kg
from appointments a join appointment_slots sl using(slot_id) join docks d using(dock_id) join shipments s using(shipment_id)
where a.appointment_status in ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS') and s.load_weight_kg > d.max_vehicle_weight_kg;

-- [Q04] Active bookings whose unload time is longer than the slot (slot minutes vs expected_unload_min)
select a.appointment_id, s.shipment_id, s.expected_unload_min, round((julianday(sl.slot_end_ts)-julianday(sl.slot_start_ts))*1440) as slot_min
from appointments a join appointment_slots sl using(slot_id) join shipments s using(shipment_id)
where a.appointment_status in ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
  and s.expected_unload_min > round((julianday(sl.slot_end_ts)-julianday(sl.slot_start_ts))*1440);

-- [Q05] Same, but with the client rule "finish at least 5 min before slot end" (open question Q1): unload + 5 > slot
select a.appointment_id, s.shipment_id, s.expected_unload_min, round((julianday(sl.slot_end_ts)-julianday(sl.slot_start_ts))*1440) as slot_min
from appointments a join appointment_slots sl using(slot_id) join shipments s using(shipment_id)
where a.appointment_status in ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
  and s.expected_unload_min + 5 > round((julianday(sl.slot_end_ts)-julianday(sl.slot_start_ts))*1440);

-- [Q06] Overrun collides with the next booking on the same dock (unload end passes the next slot start)
select a.appointment_id as first_appt, a.appointment_status, b.appointment_id as next_appt, b.appointment_status as next_status,
       sa.dock_id, sa.slot_start_ts, s.expected_unload_min, sb.slot_start_ts as next_slot_start,
       round((julianday(sa.slot_start_ts) + s.expected_unload_min/1440.0 - julianday(sb.slot_start_ts))*1440) as minutes_into_next_slot
from appointments a join appointment_slots sa using(slot_id) join shipments s using(shipment_id)
 join appointment_slots sb on sb.dock_id = sa.dock_id and sb.slot_start_ts = sa.slot_end_ts
 join appointments b on b.slot_id = sb.slot_id and b.appointment_status in ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
where a.appointment_status in ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
  and s.expected_unload_min > round((julianday(sa.slot_end_ts)-julianday(sa.slot_start_ts))*1440);

-- [Q07] Booked slot starts before the latest declared ETA (the booking cannot be met)
select a.appointment_id, a.shipment_id, a.appointment_status, sl.slot_start_ts, v.declared_eta_ts as latest_eta, v.confidence_code
from appointments a join appointment_slots sl using(slot_id)
 join eta_updates v on v.shipment_id = a.shipment_id and v.created_at = (select max(created_at) from eta_updates x where x.shipment_id = a.shipment_id)
where a.appointment_status in ('PENDING_CONFIRMATION','CONFIRMED') and v.declared_eta_ts > sl.slot_start_ts;

-- [Q08] Shipments in flight with no active appointment (history only, cancelled or never booked)
select s.shipment_id, s.current_status, s.priority_code,
       (select group_concat(a.appointment_id || ':' || a.appointment_status) from appointments a where a.shipment_id = s.shipment_id) as history
from shipments s
where s.current_status not in ('CANCELLED','COMPLETED')
  and not exists (select 1 from appointments a where a.shipment_id = s.shipment_id and a.is_current = 1
                  and a.appointment_status in ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS','COMPLETED'));

-- [Q09] Duplicate driver message: same text, two thread ids, different external ids (only the is_duplicate flag marks it)
select chat_message_id, thread_id, message_text, message_ts, external_message_id, is_duplicate
from chat_messages m
where sender_type = 'DRIVER' and exists (select 1 from chat_messages n where n.sender_type = 'DRIVER' and n.chat_message_id <> m.chat_message_id and n.message_text = m.message_text);

-- [Q10] Drivers with two or more live shipments (a message with no shipment id is ambiguous; DRV004 thread THR010)
select driver_id, count(*) as live_shipments, group_concat(shipment_id) as shipments
from shipments where current_status not in ('CANCELLED','COMPLETED') group by driver_id having count(*) > 1;

-- [Q11] The ambiguous thread and exception row themselves (shipment_id NULL, review flag set)
select t.thread_id, t.driver_id, t.shipment_id, t.thread_status, m.chat_message_id, m.message_text, m.requires_human_review, e.exception_id, e.shipment_id as exc_shipment
from chat_threads t join chat_messages m on m.thread_id = t.thread_id and m.sender_type = 'DRIVER' left join driver_exceptions e on e.thread_id = t.thread_id
where t.shipment_id is null;

-- [Q12] Missing contact data: CON005 has no email; OM004 was addressed to an address that is not in facility_contacts and FAILED
select contact_id, facility_id, contact_role, contact_name, email, phone from facility_contacts where email is null;
select operational_message_id, shipment_id, recipient_address, delivery_status from operational_messages
where recipient_address like '%@%' and recipient_address not in (select email from facility_contacts where email is not null);

-- [Q13] Uncertain ETAs: LOW confidence updates, and driver messages flagged for human review with no ETA
select eta_update_id, shipment_id, declared_eta_ts, confidence_code, note from eta_updates where confidence_code = 'LOW';
select chat_message_id, thread_id, message_text, extracted_eta_ts, requires_human_review from chat_messages where requires_human_review = 1;

-- [Q14] ETA changed on the shipment row with no eta_updates row behind it (no audit trail)
select s.shipment_id, s.original_eta_ts, s.latest_eta_ts,
       (select count(*) from eta_updates e where e.shipment_id = s.shipment_id) as eta_update_rows
from shipments s
where s.latest_eta_ts is not s.original_eta_ts
  and not exists (select 1 from eta_updates e where e.shipment_id = s.shipment_id and e.declared_eta_ts = s.latest_eta_ts);

-- [Q15] Truck shared by two drivers across shipments (VEH008, VEH012)
select vehicle_id, count(distinct driver_id) as drivers, group_concat(shipment_id || '/' || driver_id || '/' || current_status) as detail
from shipments group by vehicle_id having count(distinct driver_id) > 1;

-- [Q16] Driver with overlapping appointment windows across two shipments (DRV007): no index covers a driver
select s1.driver_id, a.appointment_id, a.appointment_status, sa.slot_start_ts, sa.slot_end_ts,
       b.appointment_id as other_appt, b.appointment_status as other_status, sb.slot_start_ts as other_start, sb.slot_end_ts as other_end
from appointments a join shipments s1 on s1.shipment_id = a.shipment_id join appointment_slots sa on sa.slot_id = a.slot_id
 join appointments b on b.appointment_id > a.appointment_id join shipments s2 on s2.shipment_id = b.shipment_id and s2.driver_id = s1.driver_id
 join appointment_slots sb on sb.slot_id = b.slot_id
where sa.slot_start_ts < sb.slot_end_ts and sb.slot_start_ts < sa.slot_end_ts;

-- [Q17] Gap the two partial unique indexes leave open: an active booking on a BLOCKED/CLOSED slot (0 rows today; nothing prevents it)
select count(*) as active_bookings_on_non_open_slots
from appointments a join appointment_slots s using(slot_id)
where a.appointment_status in ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS') and s.slot_status <> 'OPEN';

-- [Q18] Slot windows: each dock has one slot length (60 min, heavy dock 90), no overlaps on a dock, so a 75/90-min load needs a run of slots
select dock_id, round((julianday(slot_end_ts)-julianday(slot_start_ts))*1440) as slot_min, count(*) as slots from appointment_slots group by 1,2;
select s1.slot_id, s2.slot_id, s1.dock_id from appointment_slots s1 join appointment_slots s2 on s1.dock_id = s2.dock_id and s1.slot_id < s2.slot_id
 and s1.slot_start_ts < s2.slot_end_ts and s2.slot_start_ts < s1.slot_end_ts;

-- [Q19] No feasible slot: reefer dock D5 (the only Jaipur reefer dock, RULE003) has no OPEN slot at or after the 18:30 ETA of SHP1015
select s.slot_id, s.slot_start_ts from appointment_slots s join docks d using(dock_id)
where d.dock_type = 'REEFER' and d.facility_id = 'FAC-JAI-01' and s.slot_status = 'OPEN' and s.slot_start_ts >= '2026-08-04T18:30:00+05:30';

-- [Q20] Timestamp hygiene: rows whose timestamp is not +05:30 (0 means text comparison is safe)
select count(*) as bad_ts from (select slot_start_ts t from appointment_slots union all select declared_eta_ts from eta_updates union all select original_eta_ts from shipments) where t not like '%+05:30';

-- [Q21] Facility rule gaps: Gurgaon has 1 rule vs 5 for Jaipur, one shipment goes to Gurgaon, and slots do not cover opening hours
select facility_id, count(*) as rules, group_concat(rule_type) as rule_types from facility_rules group by 1;
select f.facility_id, f.open_time, f.close_time, min(substr(s.slot_start_ts,12,5)) as first_slot, max(substr(s.slot_end_ts,12,5)) as last_slot_end,
       (select count(*) from shipments x where x.destination_facility_id = f.facility_id) as shipments_to_facility
from facilities f join appointment_slots s using(facility_id) group by 1;
select facility_id, dock_type, count(*) as docks from docks group by 1,2;

-- [Q22] Boundary case (not a violation): RULE005 forbids starts AFTER 21:00; slots start exactly at 21:00 and end at close 22:00, so a 75-min load there overruns close
select s.slot_id, s.dock_id, s.slot_start_ts, s.slot_end_ts, s.slot_status from appointment_slots s
where s.facility_id = 'FAC-JAI-01' and substr(s.slot_start_ts,12,5) >= '21:00';
