# Apex Dental Scheduler

**A conversational booking assistant for dental clinic receptionists.** Type "Book a cleaning for Rahul on Friday at 10am" and the assistant collects anything missing, finds the best doctor/room/time, and books it on a live daily timetable. It handles rescheduling, cancellations, waitlists, doctor leave, room maintenance and appointments that finish early.

![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.136-009688?logo=fastapi&logoColor=white)
![Gemini](https://img.shields.io/badge/LLM-Gemini%202.5%20Flash%20Lite-4285F4?logo=googlegemini&logoColor=white)
![SQLite](https://img.shields.io/badge/DB-SQLite-003B57?logo=sqlite&logoColor=white)
[![CI](https://github.com/atomicdecay314/Dental_Scheduler/actions/workflows/ci.yml/badge.svg)](https://github.com/atomicdecay314/Dental_Scheduler/actions/workflows/ci.yml)

---

## Why

Clinic scheduling is a constraint problem hiding behind a phone call: the right **doctor** must be qualified and on duty, their **operatory** must be equipped and not under maintenance, the **duration** depends on who's doing the procedure, there must be **buffer time** for cleanup, and gaps between appointments waste chair time. Receptionists juggle all of this by hand. Apex lets them describe the booking in plain language and leaves the constraints to the scheduler.

## Features

**Chat booking**
- Multi-turn conversation that collects one missing detail per turn: procedure → date/time → patient name → contact info
- Gemini 2.5 Flash Lite extracts intent (`book`, `list`, `cancel`, `reschedule`, `early_end`, …) and entities as structured JSON
- Proposes a slot and **asks for confirmation** before anything is written
- If the requested time is taken, suggests the nearest free slot (searches up to 7 days ahead), or puts the patient on the **waitlist**
- Clear explanations when booking is impossible, e.g. which days each qualified doctor works

**Scheduling engine**
- **Idle-time optimisation:** candidate (doctor, room) pairs are scored so new bookings fill gaps instead of fragmenting the day
- **Per-doctor durations:** a procedure can take a different time depending on the doctor, with a global fallback
- **Buffers:** cleanup time (a percentage of the duration) is enforced between appointments without inflating stored end times
- **Fixed operatories:** each doctor has a primary room; a missing assignment surfaces as an actionable config error instead of a silent "no slots"
- **Double-booking prevention** in two layers: range-overlap queries, plus DB unique constraints
- **Working hours and leave:** weekday availability and leave records are checked before any slot is offered

**Day-of operations**
- **Reschedule** cancels the old slot, books the new one, and offers the freed time to the waitlist
- **End early:** when an appointment finishes ahead of time, the freed gap is calculated, and if a procedure fits, the waitlist is triggered automatically
- **Room blocks:** take an operatory out of service for maintenance; you get warnings about appointments already inside the window

**Interfaces**
- **Receptionist UI** (`/`): collapsible chat beside a live daily timetable that shows buffers, early-completion and freed time
- **Admin panel** (`/admin`): procedures and durations, waitlist (promote/remove/trigger), doctor availability and leave, room blocks, all protected by an admin key

## Architecture

```mermaid
flowchart LR
    R[Receptionist UI<br/>chat + timetable] -->|POST /chat| M[main.py<br/>session state machine]
    M -->|extract intent + entities| G[Gemini 2.5 Flash Lite]
    M --> S[scheduler.py<br/>availability · scoring · booking]
    M --> W[waitlist.py]
    S --> DB[(SQLite)]
    W --> DB
    A[Admin panel] -->|/admin/* + admin key| M
```

**Data model:** `Doctor`, `Room`, `Patient`, `Appointment`, `ProcedureConfig` (duration + buffer, per-doctor or global), `DoctorAvailability`, `DoctorLeave`, `Waitlist`, `RoomBlock`, with association tables mapping procedures to qualified doctors and equipped rooms.

## Tech stack

FastAPI · SQLAlchemy 2.0 · SQLite · Pydantic v2 · Google Gemini (`google-genai`) · Tailwind CSS + Material Symbols (single-file frontends, no build step) · Uvicorn

## Getting started

**Prerequisites:** Python 3.11+ and a [Gemini API key](https://aistudio.google.com/apikey).

```bash
git clone https://github.com/atomicdecay314/Dental_Scheduler.git
cd Dental_Scheduler

python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env               # add GEMINI_API_KEY and pick an ADMIN_KEY
python seed.py                     # doctors, rooms, hours, durations, sample patients

set -a && source .env && set +a    # load env vars (or export them manually)
uvicorn main:app --reload
```

| URL | What |
|---|---|
| http://127.0.0.1:8000 | Receptionist chat + timetable |
| http://127.0.0.1:8000/admin | Admin panel (enter your `ADMIN_KEY`) |
| http://127.0.0.1:8000/docs | Interactive API docs |

### Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `GEMINI_API_KEY` | Yes | Intent and entity extraction. The server won't start without it. |
| `ADMIN_KEY` | For `/admin/*` | Passed as `?admin_key=` on admin requests. Admin routes are locked if unset. |

## Try it

```
Book a cleaning for Rahul Patil on Friday at 10am
Book an extraction for Priya on 3rd June at 2pm
Reschedule Dhruv Sawant's filling to Monday at 11
Show appointments for Dhruv Sawant
Cancel Rahul's cleaning
```

## Seeded clinic

| Doctor | Room | Procedures | Hours |
|---|---|---|---|
| Dr. Palash Mehta | Room 1 (general) | cleaning, filling, xray | Mon–Fri 09:00–17:00 |
| Dr. Varun Kumar | Room 2 (surgical) | extraction, implant | Mon/Wed/Fri 09:00–17:00 |
| Dr. Rhea Singh | Room 3 (orthodontics) | braces consultation, retainer fitting, root canal | Tue/Thu/Sat 10:00–16:00 |

Durations range from 20 min (x-ray) to 90 min (implant, root canal), with a 10% buffer. Some doctors have overrides: Dr. Mehta's cleanings take 25 min instead of 30.

To add a procedure, add it to `seed.py` (doctor and room associations plus a `ProcedureConfig`) and to `VALID_PROCEDURES` in `main.py`, then re-seed.

## API overview

| Method | Path | Description |
|---|---|---|
| `POST` | `/chat` | Send a message (`session_id`, `message`) |
| `GET` | `/appointments` | All appointments with nested patient/doctor/room |
| `POST` | `/appointments/{id}/cancel` | Cancel an appointment |
| `POST` | `/appointments/{id}/end-early` | Mark complete early and offer the freed time to the waitlist |
| `DELETE` | `/appointments` | Clear all appointments (demo reset) |
| `GET` | `/slots?procedure=&date=` | Preview available slots |
| `GET` | `/doctors`, `/rooms` | Clinic resources |
| `GET/POST/DELETE` | `/admin/procedures` | Durations and buffers |
| `GET/POST/DELETE` | `/admin/waitlist`, `POST …/{id}/promote`, `POST …/trigger` | Waitlist management |
| `GET/POST/DELETE` | `/admin/availability`, `/admin/leave` | Working hours and leave |
| `GET/POST/DELETE` | `/admin/room-blocks` | Room maintenance windows |

## Testing

```bash
pip install httpx
python tests/verify_room_feature.py
```

This runs 22 deterministic checks on a throwaway database, with no Gemini calls or network: room assignment, room blocks, buffer re-checks, the config-error vs. no-availability distinction, and admin auth. CI runs it on every push.

## Project structure

```
├── main.py          # FastAPI app, /chat state machine, Gemini extraction, admin routes
├── scheduler.py     # Availability, duration lookup, idle-time scoring, booking
├── waitlist.py      # Waitlist add/trigger
├── models.py        # SQLAlchemy models
├── schemas.py       # Pydantic response models
├── database.py      # Engine/session
├── seed.py          # Demo clinic data
├── static/
│   ├── index.html   # Receptionist UI
│   └── admin.html   # Admin panel
└── tests/
    └── verify_room_feature.py
```

## Known limitations

- Chat session state is in memory and lost on restart; production would use Redis.
- `DELETE /appointments` is an unauthenticated demo reset.
- Clinic close time (17:00) is fixed when computing freed time.

## Acknowledgements

Built during an internship at Quandle Labs Limited (Choppr), 2026.
