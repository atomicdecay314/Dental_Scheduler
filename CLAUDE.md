# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Install dependencies
.venv/bin/pip install -r requirements.txt

# Download spaCy model (required once after install)
.venv/bin/python -m spacy download en_core_web_sm

# Seed the database with doctors, rooms, and patients
.venv/bin/python seed.py

# Start the API server (auto-reloads on file changes)
set -a && source .env && set +a && .venv/bin/uvicorn main:app --reload
```

The interactive API docs are available at `http://127.0.0.1:8000/docs` once the server is running. The chat UI is served at `http://127.0.0.1:8000`.

## Environment

Requires a `GEMINI_API_KEY` and `ADMIN_KEY` in `.env`. The server will fail to start without `GEMINI_API_KEY`. `ADMIN_KEY` is used to protect all `/admin/*` routes — pass it as `?admin_key=` on every request.

## Architecture

FastAPI + SQLAlchemy (SQLite) + Gemini API chatbot for booking dental appointments.

**Request flow:**

```
POST /chat  →  main.py (session state + Gemini extraction)
                    │
                    ├── scheduler.py  (availability checks + booking logic)
                    │        └── models.py  (Doctor, Room, Patient, Appointment,
                    │                        ProcedureConfig, Waitlist)
                    ├── waitlist.py   (add_to_waitlist, trigger_waitlist)
                    └── sessions dict  (in-memory per session_id — lost on restart)
```

**Key design decisions:**

- `sessions` in `main.py` is an in-memory dict keyed by `session_id`. It holds partial booking state (`procedure`, `start_time`, `patient_name`, `recommended_doctor_id`, `recommended_room_id`, `awaiting_confirmation`) across turns. Lost on server restart — production would use Redis.
- Gemini (`gemini-2.5-flash-lite`) extracts structured JSON (intent, procedure, datetime, patient_name) from every message. The extraction prompt is in `EXTRACTION_PROMPT` and returns one of: `book | list | cancel | reschedule | greet | unknown`.
- Procedure-to-doctor and procedure-to-room mappings use `doctor_procedures` and `room_procedures` association tables (not columns). The procedure string is the join key — it must match exactly across seed data and `VALID_PROCEDURES` in `main.py`.
- Double-booking is two-layered: range overlap queries in `scheduler.py` (`start_time < end AND end_time > start`) plus DB `UniqueConstraint` on exact `start_time` as a fallback.
- `find_best_slot` scores (doctor, room) pairs by idle-time minimisation — prefers slots that fill gaps around existing appointments. `find_next_available_slot` scans forward (in `min(duration, 30)`-minute steps plus appointment end-time candidates) up to 7 days when the requested slot is unavailable. Candidates for days where no qualified doctor is on duty are skipped before even calling `find_best_slot`.
- `AppointmentRead` in `schemas.py` returns fully nested patient/doctor/room objects plus `buffer_minutes`, `actual_end_time`, and `completed_at` — no second request needed. `Appointment.status` is one of: `scheduled`, `cancelled`, `completed`, `no_show`, `completed_early`.
- The frontend (`static/index.html`) is a single-file Tailwind + Material Symbols UI with a collapsible chat panel and a live daily timetable. It calls `POST /chat`, `GET /appointments`, `GET /doctors`, and `DELETE /appointments`. Each appointment block shows a hatched buffer band below it using `buffer_minutes` from the API.
- `static/admin.html` (served at `/admin`) is an admin panel with four tabs: **Procedures** (manage `ProcedureConfig` rows), **Waitlist** (promote, remove, and trigger reassignment), **Availability** (manage `DoctorAvailability` working hours and `DoctorLeave` records), and **Rooms** (manage `RoomBlock` records). All admin routes require `?admin_key=` matching `ADMIN_KEY`.
- **Duration lookup chain** (`scheduler.get_duration`): queries `ProcedureConfig` for matching `(procedure, doctor_id)` first → then `(procedure, doctor_id=NULL)` global fallback → raises `ValueError` if neither found.
- **Buffer convention**: `buffer_minutes` is applied only during availability checks (`Appointment.end_time > start - buffer`). The `end_time` stored on a booked `Appointment` is always `start + duration` — no buffer included in the stored value.
- **Doctor availability**: `is_doctor_available` now checks three things in order: `is_doctor_on_duty` (DoctorAvailability row must exist for that weekday and times must fall within hours), `is_doctor_on_leave` (no DoctorLeave record covering the window), and overlap with existing appointments. If no DoctorAvailability rows exist for a doctor at all, all days are allowed (backward-compat).
- **Fixed operatories**: each `Doctor` has a `primary_room_id` (FK→`rooms.id`, nullable). A doctor with `primary_room_id = NULL` is a **misconfiguration** — the booking path raises `scheduler.DoctorRoomConfigError` (caught in `/chat` and returned as an actionable message) rather than silently skipping them. `find_best_slot` returns `None` *only* for "nothing available"; the config error only surfaces when it is the actual blocker (i.e. all other qualified doctors are also unavailable). The `/slots` preview endpoint silently skips misconfigured doctors.
- **Room blocks** (`RoomBlock` model): `room_id`, `date_from`, `date_to`, `reason`, `blocked_by`. `is_room_blocked(db, room_id, start, end)` checks for any overlapping block; called at the top of `is_room_available` so blocked rooms are rejected by both selection and the `book_appointment` re-check. Managed via `/admin/room-blocks` (GET/POST/DELETE). POST rejects `date_to ≤ date_from` (HTTP 400) and returns a `warning` list if existing non-cancelled appointments fall inside the window (does not cancel them).
- **`validate_doctor_room_equipment`** in `scheduler.py`: reports (a) doctors with NULL `primary_room_id` ("Dr. X has no primary room assigned") and (b) procedures a doctor performs that their primary room is not equipped for. Returns empty list when everything is consistent.
- **`/rooms`** endpoint (`GET`): lists all rooms ordered by id, `response_model=list[RoomRead]`.
- **`/admin/room-blocks`** endpoints: GET (list all), POST (create with conflict warning), DELETE by id.

**Adding a new procedure:** add it to `seed.py` (doctor and room associations) and to `VALID_PROCEDURES` in `main.py`, then re-seed.

**Chatbot booking flow** (multi-turn, collects one missing field per turn):
1. Extract procedure → ask if missing
2. Resolve `duration_minutes` + `buffer_minutes` via `get_duration` → error if no config
3. Extract datetime → ask if missing
4. Extract patient name → ask if missing
5. Check contact info — if patient has no phone AND no email, ask and await response
6. `find_best_slot` → if taken, `find_next_available_slot` → confirm or 'waitlist' to join queue → `book_appointment`
7. If all qualified doctors are off on the requested day, returns a specific message listing each doctor's working days dynamically from `DoctorAvailability`.

**Early completion** (`POST /appointments/{id}/end-early`, chat intent `early_end`):
- Records `actual_end_time` and sets `status = "completed_early"` on the appointment.
- `compute_freed_gap` in `scheduler.py`: computes freed minutes between `actual_end_time + buffer` and the next scheduled appointment for that doctor (or clinic close at 17:00 if none). Buffer uses `get_duration` with `actual_end_time` as the reference — not original `end_time`.
- `get_minimum_procedure_duration` queries `MIN(duration_minutes)` from global `ProcedureConfig` rows; falls back to 20 if empty.
- If freed gap ≥ minimum procedure duration: `trigger_waitlist` is called for the freed window.
- Timetable renders completed_early as a green block (start → actual_end) + a grey hatched "freed" band (actual_end → original end). Legend swatches show both buffer and freed.
- "End early" button appears in the appointment popup only when the appointment is in-progress (`status === 'scheduled'` and `start_time <= now`).

**Chatbot reschedule flow** (`intent == "reschedule"`):
1. Extract patient name and procedure
2. Find earliest upcoming scheduled appointment matching that procedure
3. Ask for new datetime if not provided
4. `find_best_slot` / `find_next_available_slot` for the new time
5. Present: "Move [name]'s [procedure] from [old time] to [new time]? Type 'confirm' or 'no'."
6. On confirm: old appointment → `cancelled`, `trigger_waitlist` on freed slot, book new appointment.
