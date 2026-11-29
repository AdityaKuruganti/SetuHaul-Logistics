"""
Dock slot scheduler (standalone, no external dependencies).

Rules implemented
-----------------
* Time is divided into 15-minute slots.
* Docks are split by container size: 70% Big, 20% Medium, 10% Small (configurable).
* Some docks are refrigerated; every slot on such a dock is tagged "R".
* Goods that need refrigeration (perishable, frozen, pharma) only go to "R" docks.
* A driver may hold at most 8 slots (2 hours) per day, and those slots must form
  ONE continuous block on ONE dock (no scattered slots).
* Greedy "earliest feasible slot" with a score (wait + penalties), so a container
  prefers its own dock size, and non-reefer goods avoid reefer docks.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from enum import Enum, IntEnum
from typing import Dict, List, Optional, Tuple

SLOT_MINUTES = 15
MAX_SLOTS_PER_DRIVER_PER_DAY = 8


# --------------------------------------------------------------------------- #
# Enums & reference data
# --------------------------------------------------------------------------- #
class ContainerSize(IntEnum):
    SMALL = 1
    MEDIUM = 2
    BIG = 3


class Priority(IntEnum):  # lower number = served first
    HIGH = 1
    MEDIUM = 2
    LOW = 3


class Status(Enum):
    CONFIRMED = "CONFIRMED"
    WAITLISTED = "WAITLISTED"  # valid request, but no free window right now
    REJECTED = "REJECTED"      # breaks a rule (e.g. >8 slots, non-sequential)


# Default unload/load time (in slots) by container size.
BASE_SLOTS = {ContainerSize.SMALL: 2, ContainerSize.MEDIUM: 4, ContainerSize.BIG: 6}


@dataclass(frozen=True)
class GoodsProfile:
    extra_slots: int = 0        # extra handling time for this kind of goods
    needs_reefer: bool = False  # must use a refrigerated dock


GOODS: Dict[str, GoodsProfile] = {
    "GENERAL": GoodsProfile(),
    "FRAGILE": GoodsProfile(extra_slots=1),
    "HAZARDOUS": GoodsProfile(extra_slots=1),
    "PERISHABLE": GoodsProfile(needs_reefer=True),
    "FROZEN": GoodsProfile(needs_reefer=True),
    "PHARMA": GoodsProfile(extra_slots=1, needs_reefer=True),
}


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class DockRequest:
    request_id: str
    driver_id: str
    container_size: ContainerSize
    priority: Priority
    origin: str
    destination: str
    start: datetime                      # requested start date & time
    goods_type: str = "GENERAL"
    slots_requested: Optional[int] = None  # optional override of estimated duration


@dataclass
class Booking:
    booking_id: str
    request_id: str
    driver_id: str
    dock_id: str
    refrigerated: bool
    day: date
    start_slot: int
    n_slots: int
    container_size: ContainerSize
    goods_type: str
    direction: str  # INBOUND / OUTBOUND / UNKNOWN (informational)

    @property
    def end_slot(self) -> int:
        return self.start_slot + self.n_slots

    @property
    def start_time(self) -> datetime:
        return slot_to_datetime(self.day, self.start_slot)

    @property
    def end_time(self) -> datetime:
        return slot_to_datetime(self.day, self.end_slot)

    def slot_labels(self) -> List[dict]:
        """One entry per 15-min slot; 'R' marks refrigerated-dock slots."""
        return [
            {
                "dock": self.dock_id,
                "from": slot_to_datetime(self.day, s).strftime("%H:%M"),
                "to": slot_to_datetime(self.day, s + 1).strftime("%H:%M"),
                "R": "R" if self.refrigerated else "",
            }
            for s in range(self.start_slot, self.end_slot)
        ]


@dataclass
class BookingResult:
    status: Status
    request: DockRequest
    booking: Optional[Booking] = None
    reason: str = ""

    def __str__(self) -> str:
        if self.booking:
            b = self.booking
            r = " R" if b.refrigerated else ""
            return (f"[{self.status.value}] {self.request.request_id} -> dock {b.dock_id}{r} "
                    f"{b.start_time:%d-%b %H:%M}-{b.end_time:%H:%M} ({b.n_slots} slots)")
        return f"[{self.status.value}] {self.request.request_id}: {self.reason}"


@dataclass
class Dock:
    dock_id: str
    size: ContainerSize
    refrigerated: bool = False
    booked: Dict[Tuple[date, int], str] = field(default_factory=dict)  # (day, slot) -> booking_id

    @property
    def label(self) -> str:
        return f"{self.dock_id}{'-R' if self.refrigerated else ''}"

    def is_free(self, day: date, start: int, n: int) -> bool:
        return all((day, s) not in self.booked for s in range(start, start + n))


@dataclass
class _DriverBlock:
    """The single continuous block a driver holds on a given day."""
    dock_id: str
    start: int
    end: int  # exclusive

    @property
    def n(self) -> int:
        return self.end - self.start


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def slot_to_datetime(day: date, slot: int) -> datetime:
    return datetime.combine(day, time()) + timedelta(minutes=slot * SLOT_MINUTES)


def datetime_to_slot(dt: datetime) -> int:
    """Round UP to the next 15-minute boundary."""
    minutes = dt.hour * 60 + dt.minute + (1 if dt.second or dt.microsecond else 0)
    return -(-minutes // SLOT_MINUTES)


def allocate_docks(total: int, split: Dict[ContainerSize, float]) -> Dict[ContainerSize, int]:
    """Largest-remainder split of `total` docks; every size gets >=1 if total >= 3."""
    raw = {k: total * v for k, v in split.items()}
    counts = {k: int(v) for k, v in raw.items()}
    leftover = total - sum(counts.values())
    by_fraction = sorted(raw, key=lambda k: (raw[k] - counts[k], k), reverse=True)
    for k in by_fraction[:leftover]:
        counts[k] += 1
    if total >= len(counts):
        for k in counts:
            if counts[k] == 0:
                donor = max(counts, key=counts.get)
                counts[donor] -= 1
                counts[k] += 1
    return counts


# --------------------------------------------------------------------------- #
# Scheduler
# --------------------------------------------------------------------------- #
class DockScheduler:
    def __init__(
        self,
        total_docks: int = 10,
        size_split: Optional[Dict[ContainerSize, float]] = None,
        reefer_ratio: float = 0.3,      # share of docks (per size) that are refrigerated
        open_hour: int = 6,
        close_hour: int = 22,
        warehouse: str = "WAREHOUSE",
        fallback_penalty: int = 8,       # score cost per size-level a container "moves up"
        reefer_misuse_penalty: int = 6,  # score cost of putting non-reefer goods on an R dock
    ):
        split = size_split or {
            ContainerSize.BIG: 0.70,
            ContainerSize.MEDIUM: 0.20,
            ContainerSize.SMALL: 0.10,
        }
        self.warehouse = warehouse
        self.open_slot = open_hour * 60 // SLOT_MINUTES
        self.close_slot = close_hour * 60 // SLOT_MINUTES
        self.fallback_penalty = fallback_penalty
        self.reefer_misuse_penalty = reefer_misuse_penalty

        self.docks: List[Dock] = []
        prefix = {ContainerSize.BIG: "B", ContainerSize.MEDIUM: "M", ContainerSize.SMALL: "S"}
        counts = allocate_docks(total_docks, split)
        for size in (ContainerSize.BIG, ContainerSize.MEDIUM, ContainerSize.SMALL):
            n = counts[size]
            n_reefer = int(n * reefer_ratio + 0.5)
            for i in range(1, n + 1):
                # last docks of each group are the refrigerated ones
                self.docks.append(Dock(f"{prefix[size]}{i}", size, refrigerated=i > n - n_reefer))
        self._dock_by_id = {d.dock_id: d for d in self.docks}

        self.bookings: Dict[str, Booking] = {}
        self.waitlist: List[DockRequest] = []
        self._driver_blocks: Dict[Tuple[str, date], _DriverBlock] = {}
        self._seq = itertools.count(1)

    # ---- public API ------------------------------------------------------- #
    def slots_needed(self, req: DockRequest) -> int:
        if req.slots_requested is not None:
            return req.slots_requested
        extra = GOODS[req.goods_type.upper()].extra_slots
        return min(BASE_SLOTS[req.container_size] + extra, MAX_SLOTS_PER_DRIVER_PER_DAY)

    def book(self, req: DockRequest) -> BookingResult:
        reason = self._validate(req)
        if reason:
            return BookingResult(Status.REJECTED, req, reason=reason)

        n = self.slots_needed(req)
        day = req.start.date()
        block = self._driver_blocks.get((req.driver_id, day))
        if block:
            return self._extend_block(req, n, day, block)

        want = max(datetime_to_slot(req.start), self.open_slot)
        candidates = []  # (score, dock order, dock, start_slot)
        for order, dock in enumerate(self.docks):
            if not self._compatible(dock, req):
                continue
            penalty = self._penalty(dock, req)
            for start in range(want, self.close_slot - n + 1):  # earliest free window
                if dock.is_free(day, start, n):
                    candidates.append(((start - want) + penalty, order, dock, start))
                    break

        if not candidates:
            self.waitlist.append(req)
            return BookingResult(Status.WAITLISTED, req,
                                 reason=f"No compatible dock has {n} free consecutive slots on {day} "
                                        f"from {slot_to_datetime(day, want):%H:%M}.")
        _, _, dock, start = min(candidates, key=lambda c: (c[0], c[1]))
        return self._commit(req, dock, day, start, n)

    def schedule_batch(self, requests: List[DockRequest]) -> List[BookingResult]:
        """Process many requests: priority first, then requested time, then arrival order."""
        order = sorted(enumerate(requests), key=lambda p: (p[1].priority, p[1].start, p[0]))
        return [self.book(r) for _, r in order]

    def cancel(self, booking_id: str) -> None:
        b = self.bookings[booking_id]
        key = (b.driver_id, b.day)
        others = [x for x in self.bookings.values()
                  if x.driver_id == b.driver_id and x.day == b.day and x.booking_id != booking_id]
        if others:
            lo, hi = min(x.start_slot for x in others), max(x.end_slot for x in others)
            if sum(x.n_slots for x in others) != hi - lo:
                raise ValueError("Cancel the first or last booking in the driver's sequence "
                                 "so the remaining slots stay continuous.")
            self._driver_blocks[key] = _DriverBlock(b.dock_id, lo, hi)
        else:
            self._driver_blocks.pop(key, None)
        dock = self._dock_by_id[b.dock_id]
        for s in range(b.start_slot, b.end_slot):
            dock.booked.pop((b.day, s), None)
        del self.bookings[booking_id]

    def retry_waitlist(self) -> List[BookingResult]:
        """Re-attempt waitlisted requests (call after cancellations)."""
        pending, self.waitlist = self.waitlist, []
        return self.schedule_batch(pending)

    def render_day(self, day: date, width: int = 11,
                   from_hour: Optional[int] = None, to_hour: Optional[int] = None) -> str:
        """Text grid of the day. 'R' is shown against every slot on a refrigerated dock."""
        lo = self.open_slot if from_hour is None else from_hour * 60 // SLOT_MINUTES
        hi = self.close_slot if to_hour is None else to_hour * 60 // SLOT_MINUTES
        lines = ["Time".ljust(8) + "".join(d.label.center(width) for d in self.docks)]
        for s in range(lo, hi):
            row = f"{slot_to_datetime(day, s):%H:%M}".ljust(8)
            for d in self.docks:
                bid = d.booked.get((day, s))
                cell = (bid or "-") + (" R" if d.refrigerated else "")
                row += cell.center(width)
            lines.append(row)
        return "\n".join(lines)

    # ---- internals -------------------------------------------------------- #
    def _validate(self, req: DockRequest) -> str:
        if not req.driver_id:
            return "driver_id is required."
        if req.goods_type.upper() not in GOODS:
            return f"Unknown goods type '{req.goods_type}'. Known: {', '.join(GOODS)}."
        n = self.slots_needed(req)
        if not 1 <= n <= MAX_SLOTS_PER_DRIVER_PER_DAY:
            return f"A driver can book 1-{MAX_SLOTS_PER_DRIVER_PER_DAY} slots per day (asked for {n})."
        return ""

    @staticmethod
    def _compatible(dock: Dock, req: DockRequest) -> bool:
        needs_reefer = GOODS[req.goods_type.upper()].needs_reefer
        return dock.size >= req.container_size and (dock.refrigerated or not needs_reefer)

    def _penalty(self, dock: Dock, req: DockRequest) -> int:
        p = (dock.size - req.container_size) * self.fallback_penalty
        if dock.refrigerated and not GOODS[req.goods_type.upper()].needs_reefer:
            p += self.reefer_misuse_penalty
        return p

    def _extend_block(self, req, n, day, block: _DriverBlock) -> BookingResult:
        """Driver already has slots today: new slots must touch the existing block."""
        dock = self._dock_by_id[block.dock_id]
        if block.n + n > MAX_SLOTS_PER_DRIVER_PER_DAY:
            return BookingResult(Status.REJECTED, req,
                                 reason=f"Driver already holds {block.n} slots on {day}; adding {n} "
                                        f"exceeds the {MAX_SLOTS_PER_DRIVER_PER_DAY}-slot daily limit.")
        if not self._compatible(dock, req):
            return BookingResult(Status.REJECTED, req,
                                 reason=f"Driver's current dock {dock.label} cannot take this container/goods.")
        asked = datetime_to_slot(req.start)
        if asked == block.end:
            start = block.end
        elif asked + n == block.start:
            start = block.start - n
        else:
            return BookingResult(Status.REJECTED, req,
                                 reason=f"Slots must be sequential. Driver holds {dock.label} "
                                        f"{slot_to_datetime(day, block.start):%H:%M}-"
                                        f"{slot_to_datetime(day, block.end):%H:%M}; the next request must "
                                        f"start at {slot_to_datetime(day, block.end):%H:%M} or end at "
                                        f"{slot_to_datetime(day, block.start):%H:%M}.")
        if start < self.open_slot or start + n > self.close_slot or not dock.is_free(day, start, n):
            return BookingResult(Status.REJECTED, req,
                                 reason="The slots next to the driver's existing block are not available.")
        return self._commit(req, dock, day, start, n)

    def _commit(self, req: DockRequest, dock: Dock, day: date, start: int, n: int) -> BookingResult:
        bid = f"BK-{next(self._seq):04d}"
        if req.destination.strip().lower() == self.warehouse.lower():
            direction = "INBOUND"
        elif req.origin.strip().lower() == self.warehouse.lower():
            direction = "OUTBOUND"
        else:
            direction = "UNKNOWN"
        booking = Booking(bid, req.request_id, req.driver_id, dock.dock_id, dock.refrigerated,
                          day, start, n, req.container_size, req.goods_type.upper(), direction)
        for s in range(start, start + n):
            dock.booked[(day, s)] = bid
        self.bookings[bid] = booking

        key = (req.driver_id, day)
        blk = self._driver_blocks.get(key)
        if blk:
            blk.start, blk.end = min(blk.start, start), max(blk.end, start + n)
        else:
            self._driver_blocks[key] = _DriverBlock(dock.dock_id, start, start + n)
        return BookingResult(Status.CONFIRMED, req, booking)


# --------------------------------------------------------------------------- #
# Demo
# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    WH = "Hyderabad WH"
    sched = DockScheduler(total_docks=10, warehouse=WH)
    print("Docks:", ", ".join(f"{d.label}({d.size.name})" for d in sched.docks), "\n")

    t = lambda hh, mm: datetime(2026, 11, 27, hh, mm)
    D = DockRequest
    reqs = [
        D("R1", "DRV-1", ContainerSize.BIG, Priority.HIGH, "Mumbai", WH, t(9, 0), "GENERAL"),
        D("R2", "DRV-2", ContainerSize.BIG, Priority.HIGH, "Pune", WH, t(9, 0), "PERISHABLE"),
        D("R3", "DRV-3", ContainerSize.SMALL, Priority.LOW, "Warangal", WH, t(9, 0), "GENERAL"),
        D("R4", "DRV-4", ContainerSize.SMALL, Priority.MEDIUM, "Nalgonda", WH, t(9, 0), "FROZEN"),
        D("R5", "DRV-1", ContainerSize.SMALL, Priority.MEDIUM, "Mumbai", WH, t(10, 30), "GENERAL"),  # extends DRV-1 block
        D("R6", "DRV-1", ContainerSize.SMALL, Priority.MEDIUM, "Mumbai", WH, t(11, 0), "GENERAL"),   # would exceed 8 slots
        D("R7", "DRV-5", ContainerSize.MEDIUM, Priority.LOW, WH, "Chennai", t(9, 0), "FRAGILE"),
        D("R8", "DRV-5", ContainerSize.SMALL, Priority.LOW, WH, "Chennai", t(15, 0), "GENERAL"),     # non-sequential
    ]
    for res in sched.schedule_batch(reqs):
        print(res)

    print("\n" + sched.render_day(date(2026, 11, 27), from_hour=9, to_hour=11))
