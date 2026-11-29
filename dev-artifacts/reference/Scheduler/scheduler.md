# Dock Slot Scheduler

A standalone Python module (`dock_scheduler.py`, standard library only) that assigns a warehouse dock and a run of 15-minute slots to each arriving container.

## Business rules

| Rule | Behaviour |
|---|---|
| Slot size | 15 minutes |
| Dock mix | 70% Big, 20% Medium, 10% Small (door count; configurable) |
| Refrigerated docks | A share of each size group (default 30%) is refrigerated. Every slot on them is tagged **R** |
| Refrigerated goods | Perishable, frozen and pharma go only to R docks |
| Driver limit | Max 8 slots (2 h) per driver per day |
| Sequential slots | A driver's slots form one continuous block on one dock. No scattered slots |
| Operating hours | 06:00 to 22:00 (configurable). Bookings don't cross midnight |

## Inputs (`DockRequest`)

`request_id`, `driver_id`, `container_size` (SMALL/MEDIUM/BIG), `priority` (HIGH/MEDIUM/LOW), `origin`, `destination`, `start` (date and time), `goods_type`, and optionally `slots_requested` to override the estimated duration.

**Estimated duration** = base slots by size (Small 2, Medium 4, Big 6) + extra for goods (fragile, hazardous, pharma: +1), capped at 8.

## Algorithm

Greedy earliest-feasible-slot with scoring.

1. **Validate.** The driver ID must be present, the goods type known, and the slots between 1 and 8.
2. **Returning driver?** If the driver already holds slots that day, go to step 7. Otherwise continue.
3. **Filter docks.** The dock size must be at least the container size, and goods that need refrigeration require an R dock.
4. **Find the earliest window.** On each compatible dock, scan from the requested time (rounded up to the next 15 minutes, no earlier than opening) for `n` free consecutive slots.
5. **Score** each dock's best window and pick the lowest:
   ```
   score = wait_slots
         + 8 x (dock size - container size)        # moving up to a bigger dock
         + 6 if non-refrigerated goods use an R dock
   ```
   Ties go to dock order: Big, then Medium, then Small, with non-R docks first.
6. **Book** the slots. If no window exists, the request is **WAITLISTED**.
7. **Extension rule.** Total slots must stay at or below 8, the driver's current dock must be compatible, and the requested time must be adjacent to the existing block. Either it starts where the block ends, or it ends where the block starts. Otherwise the request is **REJECTED** with the reason.

`schedule_batch()` processes requests in order of priority, then requested time, then arrival order.

**Complexity:** O(requests x docks x slots per day), which is trivial at single-warehouse scale.

## Outcomes

| Status | Meaning |
|---|---|
| `CONFIRMED` | Booking created (dock, start, end, slot list with R tags) |
| `WAITLISTED` | Valid request, no free window. Re-run with `retry_waitlist()` after cancellations |
| `REJECTED` | Breaks a rule (over 8 slots, non-sequential, unknown goods, incompatible dock) |

## Usage

```python
from datetime import datetime
from dock_scheduler import DockScheduler, DockRequest, ContainerSize, Priority

sched = DockScheduler(total_docks=10, warehouse="Hyderabad WH")

req = DockRequest("R1", "DRV-1", ContainerSize.BIG, Priority.HIGH,
                  "Mumbai", "Hyderabad WH", datetime(2026, 11, 27, 9, 0), "PERISHABLE")
result = sched.book(req)
print(result)                         # [CONFIRMED] R1 -> dock B6 R 27-Nov 09:00-10:30 (6 slots)
print(result.booking.slot_labels())   # per-slot list with "R" markers

print(sched.render_day(datetime(2026, 11, 27).date(), from_hour=9, to_hour=11))
```

## Public API

| Method | Purpose |
|---|---|
| `book(req)` | Book one request |
| `schedule_batch(reqs)` | Book many, in priority order |
| `cancel(booking_id)` | Free slots. Only the first or last booking in a driver's sequence can be cancelled |
| `retry_waitlist()` | Re-attempt waitlisted requests |
| `render_day(day)` | Text grid of docks vs. time, with R markers |

## Tunable settings

`total_docks` (10), `size_split` (70/20/10), `reefer_ratio` (0.3), `open_hour` (6), `close_hour` (22), `fallback_penalty` (8), `reefer_misuse_penalty` (6).

## Current limitations

- Origin and destination are stored as inbound/outbound labels only. They don't influence slot choice.
- Priority matters only in batch mode. A High request can't bump an existing booking.
- Durations are fixed estimates, not learned from history.
- State is in memory. There is no persistence or API layer yet.

## Files

- `dock_scheduler.py`: the scheduler, plus a runnable demo (`python dock_scheduler.py`)
- `test_dock_scheduler.py`: 15 unit tests (`python -m unittest`)
