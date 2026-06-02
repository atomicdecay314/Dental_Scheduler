import math
from datetime import datetime, timedelta, time as _time
from sqlalchemy.orm import Session
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError

from models import (
    Doctor, Room, Patient, Appointment, ProcedureConfig,
    DoctorAvailability, DoctorLeave, RoomBlock,
    doctor_procedures, room_procedures,
)


class DoctorRoomConfigError(Exception):
    """Raised when a doctor qualified for a procedure has no usable primary room."""


# ---------------------------------------------------------------------------
# Lookup helpers — used by the chatbot to answer availability questions
# ---------------------------------------------------------------------------

def get_doctors_for_procedure(db: Session, procedure: str) -> list[Doctor]:
    """Return all doctors qualified to perform the given procedure."""
    qualified_ids = db.execute(
        select(doctor_procedures.c.doctor_id).where(
            doctor_procedures.c.procedure == procedure
        )
    ).scalars().all()
    return db.query(Doctor).filter(Doctor.id.in_(qualified_ids)).all()


def get_rooms_for_procedure(db: Session, procedure: str) -> list[Room]:
    """Return all rooms equipped for the given procedure."""
    equipped_ids = db.execute(
        select(room_procedures.c.room_id).where(
            room_procedures.c.procedure == procedure
        )
    ).scalars().all()
    return db.query(Room).filter(Room.id.in_(equipped_ids)).all()


def validate_doctor_room_equipment(db: Session) -> list[str]:
    """
    Verify the invariant: for every doctor with a primary_room_id set, the set of
    procedures that doctor performs (doctor_procedures) must be a subset of the
    procedures their primary room is equipped for (room_procedures).

    Returns a list of human-readable violation strings; an empty list means the
    data is consistent. Doctors without a primary_room_id are skipped, so this is
    safe to call before the primary_room_id column exists (it reads via getattr).
    """
    violations: list[str] = []
    for doctor in db.query(Doctor).all():
        primary_room_id = getattr(doctor, "primary_room_id", None)
        if primary_room_id is None:
            violations.append(f"{doctor.name} has no primary room assigned.")
            continue
        doctor_procs = set(db.execute(
            select(doctor_procedures.c.procedure).where(
                doctor_procedures.c.doctor_id == doctor.id
            )
        ).scalars().all())
        room_procs = set(db.execute(
            select(room_procedures.c.procedure).where(
                room_procedures.c.room_id == primary_room_id
            )
        ).scalars().all())
        for proc in sorted(doctor_procs - room_procs):
            violations.append(
                f"{doctor.name} performs '{proc}' but their primary room "
                f"(room_id={primary_room_id}) is not equipped for it."
            )
    return violations


def get_duration(db: Session, procedure: str, doctor_id: int | None) -> tuple[int, float]:
    """
    Return (duration_minutes, buffer_pct) for a procedure.
    Checks doctor-specific config first, then global fallback (doctor_id=NULL).
    Raises ValueError if no config exists for the procedure.
    """
    if doctor_id is not None:
        row = db.query(ProcedureConfig).filter(
            ProcedureConfig.procedure == procedure,
            ProcedureConfig.doctor_id == doctor_id,
        ).first()
        if row:
            return row.duration_minutes, row.buffer_pct

    row = db.query(ProcedureConfig).filter(
        ProcedureConfig.procedure == procedure,
        ProcedureConfig.doctor_id.is_(None),
    ).first()
    if row:
        return row.duration_minutes, row.buffer_pct

    raise ValueError(f"No procedure config for {procedure}")


def get_buffer_minutes(duration_minutes: int, buffer_pct: float) -> int:
    return math.ceil(duration_minutes * buffer_pct / 100)


def get_minimum_procedure_duration(db: Session) -> int:
    """Return the smallest global duration_minutes across all procedure configs, or 20 as fallback."""
    result = db.query(func.min(ProcedureConfig.duration_minutes)).filter(
        ProcedureConfig.doctor_id.is_(None)
    ).scalar()
    return result if result is not None else 20


def get_next_appointment_for_doctor(db: Session, doctor_id: int, after: datetime) -> "Appointment | None":
    """Return the earliest scheduled appointment for a doctor after a given time."""
    return (
        db.query(Appointment)
        .filter(
            Appointment.doctor_id == doctor_id,
            Appointment.status == "scheduled",
            Appointment.start_time > after,
        )
        .order_by(Appointment.start_time)
        .first()
    )


def compute_freed_gap(db: Session, appointment: "Appointment") -> int:
    """
    Compute freed minutes between actual_end_time + buffer and the next appointment (or clinic close).
    appointment.actual_end_time must be set before calling this.
    """
    dur, buf_pct = get_duration(db, appointment.procedure, appointment.doctor_id)
    buf = get_buffer_minutes(dur, buf_pct)
    effective_freed_start = appointment.actual_end_time + timedelta(minutes=buf)
    next_appt = get_next_appointment_for_doctor(db, appointment.doctor_id, after=appointment.actual_end_time)
    if next_appt is None:
        clinic_close = appointment.end_time.replace(hour=17, minute=0, second=0, microsecond=0)
        gap = (clinic_close - effective_freed_start).total_seconds() / 60
    else:
        gap = (next_appt.start_time - effective_freed_start).total_seconds() / 60
    return int(gap)


def get_or_create_patient(db: Session, name: str, phone: str | None = None, email: str | None = None) -> Patient:
    """Return an existing patient matched by name, or create a new one."""
    patient = db.query(Patient).filter(Patient.name == name).first()
    if not patient:
        patient = Patient(name=name, phone=phone, email=email)
        db.add(patient)
        db.flush()  # get the id without committing
    return patient


# ---------------------------------------------------------------------------
# Availability check — core double-booking logic
# ---------------------------------------------------------------------------

def is_doctor_on_duty(db: Session, doctor_id: int, start: datetime, end: datetime) -> bool:
    """True if a DoctorAvailability row covers start's weekday and start/end times fall within it.
    Returns True when no availability rows exist at all (backward-compat with unseeded DBs)."""
    avail = db.query(DoctorAvailability).filter(
        DoctorAvailability.doctor_id == doctor_id,
        DoctorAvailability.day_of_week == start.weekday(),
    ).first()
    if avail is None:
        # If there are *any* rows for this doctor, the absence means day off.
        # If there are no rows at all (unseeded), allow the slot.
        has_any = db.query(DoctorAvailability).filter(
            DoctorAvailability.doctor_id == doctor_id
        ).first()
        return has_any is None
    avail_start = _time(*map(int, avail.start_time.split(":")))
    avail_end   = _time(*map(int, avail.end_time.split(":")))
    return start.time() >= avail_start and end.time() <= avail_end


def is_doctor_on_leave(db: Session, doctor_id: int, start: datetime, end: datetime) -> bool:
    """True if any leave record fully covers the start–end window."""
    leave = db.query(DoctorLeave).filter(
        DoctorLeave.doctor_id == doctor_id,
        DoctorLeave.date_from <= start,
        DoctorLeave.date_to   >= end,
    ).first()
    return leave is not None


def is_doctor_available(db: Session, doctor_id: int, start: datetime, end: datetime, buffer_minutes: int = 0) -> bool:
    """True if the doctor is on duty, not on leave, and has no conflicting appointment."""
    if not is_doctor_on_duty(db, doctor_id, start, end):
        return False
    if is_doctor_on_leave(db, doctor_id, start, end):
        return False
    effective_start = start - timedelta(minutes=buffer_minutes)
    conflict = db.query(Appointment).filter(
        Appointment.doctor_id == doctor_id,
        Appointment.status != "cancelled",
        Appointment.start_time < end,
        Appointment.end_time > effective_start,
    ).first()
    return conflict is None


def is_room_blocked(db: Session, room_id: int, start: datetime, end: datetime) -> bool:
    """True if any RoomBlock covers any part of [start, end)."""
    block = db.query(RoomBlock).filter(
        RoomBlock.room_id == room_id,
        RoomBlock.date_from < end,
        RoomBlock.date_to > start,
    ).first()
    return block is not None


def is_room_available(db: Session, room_id: int, start: datetime, end: datetime, buffer_minutes: int = 0) -> bool:
    """True if the room is not blocked and has no appointment overlapping the window (respecting buffer)."""
    if is_room_blocked(db, room_id, start, end):
        return False
    effective_start = start - timedelta(minutes=buffer_minutes)
    conflict = db.query(Appointment).filter(
        Appointment.room_id == room_id,
        Appointment.status != "cancelled",
        Appointment.start_time < end,
        Appointment.end_time > effective_start,
    ).first()
    return conflict is None


def score_idle_time(db: Session, doctor_id: int, room_id: int, start: datetime, end: datetime) -> float:
    """
    Lower score = less idle time = better fit.

    Sums the gaps between the proposed slot and the nearest existing appointments
    before and after it, for both the doctor and room. A slot that tightly fills
    a gap scores lower than one that creates a long empty stretch.
    If no existing appointments exist for a resource, that gap is treated as a
    large number so we prefer filling around already-busy doctors/rooms.
    """
    def gap_score(filter_before: list, filter_after: list) -> float:
        prev = (
            db.query(Appointment)
            .filter(*filter_before)
            .order_by(Appointment.end_time.desc())
            .first()
        )
        nxt = (
            db.query(Appointment)
            .filter(*filter_after)
            .order_by(Appointment.start_time)
            .first()
        )
        before = (start - prev.end_time).total_seconds() if prev else 86_400
        after  = (nxt.start_time - end).total_seconds()  if nxt  else 86_400
        return before + after

    doctor_score = gap_score(
        [Appointment.doctor_id == doctor_id, Appointment.end_time <= start],
        [Appointment.doctor_id == doctor_id, Appointment.start_time >= end],
    )
    room_score = gap_score(
        [Appointment.room_id == room_id, Appointment.end_time <= start],
        [Appointment.room_id == room_id, Appointment.start_time >= end],
    )
    return doctor_score + room_score


def find_best_slot(
    db: Session,
    procedure: str,
    start: datetime,
    end: datetime,
    buffer_minutes: int = 0,
) -> tuple[Doctor, Room] | None:
    """
    Return the available (doctor, room) pair that minimises idle time around
    the proposed slot. Returns None if nothing is available (schedule full).
    Raises DoctorRoomConfigError if a qualified doctor has no usable primary room
    AND that misconfiguration is the sole reason no booking is possible.
    """
    doctors = get_doctors_for_procedure(db, procedure)

    best: tuple[Doctor, Room] | None = None
    best_score = float("inf")
    config_errors: list[DoctorRoomConfigError] = []

    for doctor in doctors:
        if not is_doctor_available(db, doctor.id, start, end, buffer_minutes):
            continue  # off-duty / full — normal
        if doctor.primary_room_id is None:
            config_errors.append(DoctorRoomConfigError(
                f"{doctor.name} has no room assigned. Please contact an administrator."
            ))
            continue
        room = db.get(Room, doctor.primary_room_id)
        if room is None:
            config_errors.append(DoctorRoomConfigError(
                f"{doctor.name}'s assigned room no longer exists. Please contact an administrator."
            ))
            continue
        # Equipment check: this doctor's primary room must support the procedure
        equipped = db.execute(
            select(room_procedures.c.room_id).where(
                room_procedures.c.room_id == room.id,
                room_procedures.c.procedure == procedure,
            )
        ).first()
        if not equipped:
            continue  # room not equipped for this procedure — normal skip
        if not is_room_available(db, room.id, start, end, buffer_minutes):
            continue  # busy or blocked — normal
        score = score_idle_time(db, doctor.id, room.id, start, end)
        if score < best_score:
            best_score = score
            best = (doctor, room)

    if best is not None:
        return best
    if config_errors:
        raise config_errors[0]
    return None


def find_next_available_slot(
    db: Session,
    procedure: str,
    from_time: datetime,
    duration_minutes: int,
    buffer_minutes: int = 0,
    clinic_start: int = 9,
    clinic_end: int = 17,
    max_days: int = 7,
) -> tuple[Doctor, Room, datetime] | None:
    """
    Scan forward from from_time to find the next available (doctor, room, start).
    Uses min(duration, 30)-minute steps plus appointment end-times as candidate
    starts so gaps between back-to-back appointments are never missed.
    Looks up to max_days ahead. Returns None if nothing found.
    """
    deadline = from_time + timedelta(days=max_days)
    step = timedelta(minutes=min(duration_minutes, 30))

    # Collect scan-based candidates starting from next step after from_time
    base = from_time.replace(second=0, microsecond=0)
    candidates: set[datetime] = set()
    t = base + step
    while t < deadline:
        if clinic_start <= t.hour < clinic_end:
            candidates.add(t)
        t += step

    # Add appointment end-time + buffer candidates for relevant doctors
    doctor_ids = [d.id for d in get_doctors_for_procedure(db, procedure)]
    if doctor_ids:
        existing = db.query(Appointment).filter(
            Appointment.doctor_id.in_(doctor_ids),
            Appointment.status != "cancelled",
            Appointment.end_time >= from_time,
            Appointment.end_time <= deadline,
        ).all()
        for appt in existing:
            candidate = appt.end_time + timedelta(minutes=buffer_minutes)
            if clinic_start <= candidate.hour < clinic_end:
                candidates.add(candidate)

    # Determine which days of week at least one qualified doctor is on duty.
    # If no DoctorAvailability rows exist at all, allow all days (unseeded DB).
    duty_weekdays: set[int] | None = None
    if doctor_ids:
        avail_rows = db.query(DoctorAvailability).filter(
            DoctorAvailability.doctor_id.in_(doctor_ids)
        ).all()
        if avail_rows:
            duty_weekdays = {r.day_of_week for r in avail_rows}

    if duty_weekdays is not None:
        candidates = {c for c in candidates if c.weekday() in duty_weekdays}

    for slot_time in sorted(candidates):
        if slot_time <= from_time:
            continue
        slot_end = slot_time + timedelta(minutes=duration_minutes)
        # Don't allow slots that run past clinic close
        if slot_end > slot_time.replace(hour=clinic_end, minute=0, second=0, microsecond=0):
            continue
        result = find_best_slot(db, procedure, slot_time, slot_end, buffer_minutes)
        if result:
            return result[0], result[1], slot_time

    return None


# ---------------------------------------------------------------------------
# Booking
# ---------------------------------------------------------------------------

def book_appointment(
    db: Session,
    patient_id: int,
    doctor_id: int,
    room_id: int,
    procedure: str,
    start: datetime,
    end: datetime,
) -> Appointment:
    """
    Create and persist an appointment after confirming no double-booking.
    Raises ValueError if the doctor or room is not available in the window,
    or if room_id does not match the doctor's primary room.
    """
    doctor = db.get(Doctor, doctor_id)
    if doctor is None:
        raise ValueError(f"Doctor {doctor_id} not found.")
    if doctor.primary_room_id is not None and room_id != doctor.primary_room_id:
        raise ValueError(
            f"Room {room_id} is not {doctor.name}'s assigned room (expected room {doctor.primary_room_id})."
        )
    # Resolve buffer so the integrity re-check matches the selection logic
    try:
        dur, buf_pct = get_duration(db, procedure, doctor_id)
        buffer_minutes = get_buffer_minutes(dur, buf_pct)
    except ValueError:
        buffer_minutes = 0
    if not is_doctor_available(db, doctor_id, start, end, buffer_minutes):
        raise ValueError(f"Doctor {doctor_id} is not available from {start} to {end}.")
    if not is_room_available(db, room_id, start, end, buffer_minutes):
        raise ValueError(f"Room {room_id} is not available from {start} to {end}.")

    appointment = Appointment(
        patient_id=patient_id,
        doctor_id=doctor_id,
        room_id=room_id,
        procedure=procedure,
        start_time=start,
        end_time=end,
        status="scheduled",
    )
    db.add(appointment)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ValueError(f"Slot at {start} is already booked (unique constraint).")
    db.refresh(appointment)
    return appointment


# ---------------------------------------------------------------------------
# Read helpers — used by the chatbot to report existing bookings
# ---------------------------------------------------------------------------

def get_patient_appointments(db: Session, patient_id: int) -> list[Appointment]:
    """Return all upcoming appointments for a patient, ordered by start time."""
    return (
        db.query(Appointment)
        .filter(
            Appointment.patient_id == patient_id,
            Appointment.start_time >= datetime.now(),
        )
        .order_by(Appointment.start_time)
        .all()
    )


def get_all_appointments(db: Session) -> list[Appointment]:
    """Return all appointments ordered by start time. Useful for admin/debug."""
    return db.query(Appointment).order_by(Appointment.start_time).all()
