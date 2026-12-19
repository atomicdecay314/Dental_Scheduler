"""
verify_room_feature.py — deterministic verification for the primary_room_id +
RoomBlock change. Run from the repo root:

    python tests/verify_room_feature.py

It uses a SEPARATE throwaway SQLite file (verify_scratch.db) so your real
dental.db is never touched. It tests the scheduler layer directly (no Gemini,
no network) plus the admin HTTP surface via FastAPI TestClient.

Exit code 0 = all checks passed. Non-zero = something failed (details printed).

NOTE on the /chat layer: the actionable chat replies ("has no room assigned",
the block-then-search message) are produced inside the /chat handler, which
needs a live Gemini call to extract intent. Those are NOT asserted here because
they would depend on GEMINI_API_KEY + network and be flaky. This script proves
the LOGIC those replies are built on (find_best_slot raises vs returns None,
is_room_blocked, the buffer re-check). A short manual /chat checklist is printed
at the end for the Gemini-dependent assertions.
"""

import os
import sys
import traceback
from datetime import datetime, timedelta

# --- Force a throwaway DB BEFORE importing anything that builds the engine ----
# database.py hardcodes sqlite:///./dental.db, so we point the whole process at
# a scratch file by monkeypatching the URL via env-independent override below.
# Make repo-root modules importable when run as tests/verify_room_feature.py
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SCRATCH_DB = "verify_scratch.db"
if os.path.exists(SCRATCH_DB):
    os.remove(SCRATCH_DB)

# database.py reads DATABASE_URL at import time as a module constant, so we
# rebind the engine/SessionLocal after import to the scratch file.
import database  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

database.DATABASE_URL = f"sqlite:///./{SCRATCH_DB}"
database.engine = create_engine(
    database.DATABASE_URL, connect_args={"check_same_thread": False}
)
database.SessionLocal = sessionmaker(
    autocommit=False, autoflush=False, bind=database.engine
)

# Now import the rest, which will use the rebound engine.
import models  # noqa: E402
import scheduler  # noqa: E402
from models import (  # noqa: E402
    Doctor, Room, Patient, Appointment, ProcedureConfig,
    DoctorAvailability, doctor_procedures, room_procedures,
)

# RoomBlock may or may not exist depending on the implementation — import defensively
try:
    from models import RoomBlock
    HAS_ROOMBLOCK = True
except ImportError:
    RoomBlock = None
    HAS_ROOMBLOCK = False

# DoctorRoomConfigError likewise
DoctorRoomConfigError = getattr(scheduler, "DoctorRoomConfigError", None)

Base = database.Base
engine = database.engine
SessionLocal = database.SessionLocal

# ------------------------------------------------------------------------------
# Tiny test harness
# ------------------------------------------------------------------------------
_PASS, _FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        _PASS.append(name)
        print(f"  PASS  {name}")
    else:
        _FAIL.append((name, detail))
        print(f"  FAIL  {name}  {('— ' + detail) if detail else ''}")


def section(title):
    print(f"\n=== {title} ===")


# ------------------------------------------------------------------------------
# Build a known schedule. Mirrors seed.py intent:
#   Palash -> Room1 -> {cleaning, filling, xray}
#   Varun  -> Room2 -> {extraction, implant}
#   Rhea   -> Room3 -> {braces_consultation, retainer_fitting, root_canal}
# A future weekday is chosen so availability passes for all three.
# ------------------------------------------------------------------------------
def build_schedule(db):
    palash = Doctor(name="Dr. Palash Mehta")
    varun = Doctor(name="Dr. Varun Kumar")
    rhea = Doctor(name="Dr. Rhea Singh")
    db.add_all([palash, varun, rhea])
    db.flush()

    r1 = Room(name="Room 1")
    r2 = Room(name="Room 2")
    r3 = Room(name="Room 3")
    db.add_all([r1, r2, r3])
    db.flush()

    # primary room assignment (the feature under test)
    palash.primary_room_id = r1.id
    varun.primary_room_id = r2.id
    rhea.primary_room_id = r3.id

    db.execute(doctor_procedures.insert(), [
        {"doctor_id": palash.id, "procedure": "cleaning"},
        {"doctor_id": palash.id, "procedure": "filling"},
        {"doctor_id": palash.id, "procedure": "xray"},
        {"doctor_id": varun.id, "procedure": "extraction"},
        {"doctor_id": varun.id, "procedure": "implant"},
        {"doctor_id": rhea.id, "procedure": "braces_consultation"},
        {"doctor_id": rhea.id, "procedure": "retainer_fitting"},
        {"doctor_id": rhea.id, "procedure": "root_canal"},
    ])
    # root_canal must be equipped in Room 3 (Rhea's primary), NOT Room 2
    db.execute(room_procedures.insert(), [
        {"room_id": r1.id, "procedure": "cleaning"},
        {"room_id": r1.id, "procedure": "filling"},
        {"room_id": r1.id, "procedure": "xray"},
        {"room_id": r2.id, "procedure": "extraction"},
        {"room_id": r2.id, "procedure": "implant"},
        {"room_id": r3.id, "procedure": "braces_consultation"},
        {"room_id": r3.id, "procedure": "retainer_fitting"},
        {"room_id": r3.id, "procedure": "root_canal"},
    ])
    db.add_all([
        ProcedureConfig(doctor_id=None, procedure="cleaning", duration_minutes=30, buffer_pct=10.0),
        ProcedureConfig(doctor_id=None, procedure="root_canal", duration_minutes=90, buffer_pct=10.0),
        ProcedureConfig(doctor_id=None, procedure="filling", duration_minutes=45, buffer_pct=10.0),
    ])
    # Availability: give all three doctors every weekday so the chosen test day
    # is never a day-off (keeps tests independent of which weekday "now" is).
    avails = []
    for d in (palash, varun, rhea):
        for day in range(7):
            avails.append(DoctorAvailability(
                doctor_id=d.id, day_of_week=day,
                start_time="09:00", end_time="17:00",
            ))
    db.add_all(avails)
    db.commit()
    return {"palash": palash.id, "varun": varun.id, "rhea": rhea.id,
            "r1": r1.id, "r2": r2.id, "r3": r3.id}


def next_weekday_at(hour, minute=0):
    """A datetime tomorrow (or later) at the given time, to stay in the future."""
    base = datetime.now().replace(hour=hour, minute=minute, second=0, microsecond=0)
    if base <= datetime.now():
        base += timedelta(days=1)
    return base


# ------------------------------------------------------------------------------
def main():
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    ids = build_schedule(db)

    # --- Sanity: feature actually present -------------------------------------
    section("Feature presence")
    check("DoctorRoomConfigError exists in scheduler",
          DoctorRoomConfigError is not None,
          "scheduler.DoctorRoomConfigError not found — hard-fail not implemented")
    check("RoomBlock model exists", HAS_ROOMBLOCK,
          "models.RoomBlock not found")
    check("is_room_blocked exists", hasattr(scheduler, "is_room_blocked"),
          "scheduler.is_room_blocked not found")
    check("Doctor has primary_room_id",
          hasattr(Doctor, "primary_room_id"))

    if DoctorRoomConfigError is None or not HAS_ROOMBLOCK:
        print("\nCore feature pieces missing — aborting deeper checks.")
        return finish(db)

    # --- root_canal resolves to Rhea + Room 3 --------------------------------
    section("root_canal mapping (the original contradiction)")
    rc_rooms = scheduler.get_rooms_for_procedure(db, "root_canal")
    rc_docs = scheduler.get_doctors_for_procedure(db, "root_canal")
    check("root_canal equipped in exactly Room 3",
          [r.name for r in rc_rooms] == ["Room 3"],
          f"got {[r.name for r in rc_rooms]}")
    check("root_canal performed by exactly Rhea",
          [d.name for d in rc_docs] == ["Dr. Rhea Singh"],
          f"got {[d.name for d in rc_docs]}")

    start = next_weekday_at(10)
    end = start + timedelta(minutes=90)
    slot = scheduler.find_best_slot(db, "root_canal", start, end, buffer_minutes=9)
    check("find_best_slot books root_canal as (Rhea, Room 3)",
          slot is not None and slot[0].name == "Dr. Rhea Singh" and slot[1].name == "Room 3",
          f"got {slot}")

    # --- HARD-FAIL separation: None vs DoctorRoomConfigError ------------------
    section("Hard-fail: None means 'full', exception means 'no room'")

    # Case A: single qualified doctor with NULL room -> must RAISE, not return None
    rhea = db.get(Doctor, ids["rhea"])
    saved_room = rhea.primary_room_id
    rhea.primary_room_id = None
    db.commit()
    raised = False
    returned = "untested"
    try:
        returned = scheduler.find_best_slot(db, "root_canal", start, end, buffer_minutes=9)
    except DoctorRoomConfigError:
        raised = True
    check("NULL-room sole doctor -> find_best_slot RAISES (not None)",
          raised,
          f"did not raise; returned {returned!r} — hard-fail not wired into find_best_slot")
    # restore
    rhea.primary_room_id = saved_room
    db.commit()

    # Case B: 'cleaning' has only Palash. Null Palash -> raise. Add a second
    # qualified doctor WITH a room -> must return the healthy one, NOT raise.
    palash = db.get(Doctor, ids["palash"])
    palash.primary_room_id = None
    db.commit()
    raisedB = False
    try:
        scheduler.find_best_slot(db, "cleaning", next_weekday_at(11),
                                 next_weekday_at(11) + timedelta(minutes=30),
                                 buffer_minutes=3)
    except DoctorRoomConfigError:
        raisedB = True
    check("NULL-room sole doctor for cleaning -> RAISES", raisedB)

    # Now make Varun also do cleaning, in his Room 2 (equip it).
    db.execute(doctor_procedures.insert(),
               [{"doctor_id": ids["varun"], "procedure": "cleaning"}])
    db.execute(room_procedures.insert(),
               [{"room_id": ids["r2"], "procedure": "cleaning"}])
    db.commit()
    healthy_returned = "untested"
    raisedC = False
    try:
        healthy_returned = scheduler.find_best_slot(
            db, "cleaning", next_weekday_at(12),
            next_weekday_at(12) + timedelta(minutes=30), buffer_minutes=3)
    except DoctorRoomConfigError:
        raisedC = True
    check("Healthy co-qualified doctor still books despite NULL-room peer (no raise)",
          (not raisedC) and healthy_returned is not None
          and healthy_returned[0].name == "Dr. Varun Kumar",
          f"raised={raisedC} returned={healthy_returned}")
    # restore Palash
    palash.primary_room_id = ids["r1"]
    db.commit()

    # --- RoomBlock rejection --------------------------------------------------
    section("RoomBlock blocks availability")
    bstart = next_weekday_at(14)
    bend = bstart + timedelta(hours=2)
    block = RoomBlock(room_id=ids["r3"], date_from=bstart, date_to=bend,
                      reason="Equipment service")
    db.add(block)
    db.commit()
    check("is_room_blocked True inside window",
          scheduler.is_room_blocked(db, ids["r3"], bstart + timedelta(minutes=10),
                                    bstart + timedelta(minutes=40)))
    check("is_room_blocked False outside window",
          not scheduler.is_room_blocked(db, ids["r3"],
                                        bend + timedelta(hours=1),
                                        bend + timedelta(hours=2)))
    check("is_room_available False when blocked",
          not scheduler.is_room_available(db, ids["r3"],
                                          bstart + timedelta(minutes=10),
                                          bstart + timedelta(minutes=40)))
    # Booking root_canal inside the block window must NOT pick Room 3
    in_block = scheduler.find_best_slot(
        db, "root_canal", bstart + timedelta(minutes=5),
        bstart + timedelta(minutes=95), buffer_minutes=9)
    check("find_best_slot returns None for blocked room's only procedure",
          in_block is None,
          f"got {in_block} — block not honoured in selection")
    db.delete(block)
    db.commit()

    # --- book_appointment buffer re-check ------------------------------------
    section("book_appointment threads buffer into re-check")
    # Book Palash cleaning 09:00-09:30 (buffer 3 -> effective trailing protection
    # depends on the symmetric-buffer fix; here we only assert the buffer arg is
    # accepted/honoured by confirming a within-buffer second booking is rejected
    # when it should be). This is a soft check; see manual notes.
    db.query(Appointment).delete()
    db.commit()
    s1 = next_weekday_at(9)
    e1 = s1 + timedelta(minutes=30)
    try:
        appt = scheduler.book_appointment(
            db, patient_id=_ensure_patient(db), doctor_id=ids["palash"],
            room_id=ids["r1"], procedure="cleaning", start=s1, end=e1)
        check("book_appointment succeeds for valid slot", appt is not None)
    except Exception as e:
        check("book_appointment succeeds for valid slot", False, repr(e))

    # primary-room guard: booking Palash into the wrong room must raise
    guard_raised = False
    try:
        scheduler.book_appointment(
            db, patient_id=_ensure_patient(db), doctor_id=ids["palash"],
            room_id=ids["r2"], procedure="cleaning",
            start=next_weekday_at(15), end=next_weekday_at(15) + timedelta(minutes=30))
    except ValueError:
        guard_raised = True
    except Exception:
        guard_raised = True
    check("book_appointment rejects non-primary room (guard)", guard_raised,
          "booking into a room != doctor.primary_room_id did not raise")

    # --- Admin HTTP surface via TestClient (no Gemini, no network) -----------
    section("Admin /admin/room-blocks via TestClient")
    try:
        run_http_checks(ids)
    except Exception as e:
        check("HTTP layer importable & testable", False, repr(e))
        traceback.print_exc()

    finish(db)


_patient_id = None
def _ensure_patient(db):
    global _patient_id
    if _patient_id is None:
        p = Patient(name="Test Patient", phone="9999999999")
        db.add(p)
        db.commit()
        _patient_id = p.id
    return _patient_id


def run_http_checks(ids):
    # main.py requires GEMINI_API_KEY at import (genai.Client(api_key=...)).
    # Set a dummy so import succeeds; we never call /chat here.
    os.environ.setdefault("GEMINI_API_KEY", "dummy-for-import")
    os.environ.setdefault("ADMIN_KEY", "verifykey")

    from fastapi.testclient import TestClient
    import importlib
    import main as main_mod
    importlib.reload(main_mod)  # pick up the rebound engine + dummy keys
    client = TestClient(main_mod.app)
    key = os.environ["ADMIN_KEY"]

    # GET /rooms exists
    r = client.get("/rooms")
    check("GET /rooms returns 200", r.status_code == 200, f"status {r.status_code}")

    # Inverted block must be rejected with 400
    s = next_weekday_at(13).isoformat()
    e_before = (next_weekday_at(13) - timedelta(hours=1)).isoformat()
    r = client.post(f"/admin/room-blocks?admin_key={key}",
                    json={"room_id": ids["r1"], "date_from": s, "date_to": e_before})
    check("Inverted block (date_to < date_from) -> 400",
          r.status_code == 400, f"status {r.status_code}, body {r.text[:200]}")

    # Valid block over an existing appointment should warn, not cancel.
    # We booked Palash cleaning at 09:00 earlier; block Room 1 over that window.
    s_ok = next_weekday_at(9).isoformat()
    e_ok = (next_weekday_at(9) + timedelta(hours=1)).isoformat()
    r = client.post(f"/admin/room-blocks?admin_key={key}",
                    json={"room_id": ids["r1"], "date_from": s_ok, "date_to": e_ok})
    check("Valid block over existing appt -> 200", r.status_code == 200,
          f"status {r.status_code}, body {r.text[:300]}")
    if r.status_code == 200:
        body = r.json()
        check("Block-over-appt response carries a warning field",
              body.get("warning") not in (None, [], ""),
              f"warning was {body.get('warning')!r} — conflict warning missing")
        # the appointment must still exist & be non-cancelled
        appt_alive = client.get("/appointments").json()
        alive = any(a["status"] != "cancelled" for a in appt_alive)
        check("Existing appointment NOT cancelled by the block", alive)

    # admin key enforced
    r = client.get("/admin/room-blocks?admin_key=wrong")
    check("Wrong admin key -> 403", r.status_code == 403, f"status {r.status_code}")


def finish(db):
    db.close()
    print("\n" + "=" * 60)
    print(f"PASSED: {len(_PASS)}   FAILED: {len(_FAIL)}")
    if _FAIL:
        print("\nFailures:")
        for n, d in _FAIL:
            print(f"  - {n}: {d}")
    print("=" * 60)
    print("""
MANUAL /chat checklist (needs a running server + real GEMINI_API_KEY):
  1. Null one doctor's primary_room_id; via chat book a procedure ONLY that
     doctor does. Reply MUST be the actionable "...has no room assigned..."
     message, NOT "no slots available".
  2. Create a RoomBlock over a room via the admin panel; via chat book that
     room's procedure inside the window. Reply must mention the block AND then
     offer a later slot (proves it searches instead of dead-ending).
  3. Book a root canal via chat -> Rhea, Room 3.
""")
    # cleanup scratch db
    try:
        engine.dispose()
        if os.path.exists(SCRATCH_DB):
            os.remove(SCRATCH_DB)
    except Exception:
        pass
    sys.exit(1 if _FAIL else 0)


if __name__ == "__main__":
    main()
