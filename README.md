# Hospital Staff Scheduling API

> A production-style shift scheduling and conflict-detection system built with FastAPI.
> Automatically prevents double-booking and flags staff members whose weekly scheduled hours exceed role-based safety limits.

---

## Overview

This API simulates the backend of a hospital shift-scheduling system. When a shift is assigned to a staff member, the system:

1. Checks whether that staff member is **already scheduled** for a shift on the same date
2. **Rejects** the assignment outright if a conflict exists (409 Conflict)
3. Computes the shift's **duration** automatically from start/end times
4. Separately tracks **weekly hour limits** per role, flagging staff who exceed safe thresholds

The core design principle: **the same person can never be assigned two shifts on the same day.** This is checked before any write occurs, keeping the schedule physically realistic at all times.

---

## Scheduling Architecture

```
POST /shifts
       |
       v
Look up staff member (role, max_weekly_hours)
       |
       v
   Found?
       |                                |
      NO                               YES
       |                                |
       v                                v
   404 Not Found          Check for existing shift on same date
                                         |
                                    Conflict found?
                                         |                |
                                        YES               NO
                                         |                |
                                         v                v
                                409 Conflict       INSERT shift
                                (no write)         (single write,
                                                     no transaction
                                                     needed)
                                                          |
                                                          v
                                              Compute duration_hours,
                                              return response
```

---

## Staff Roles

| Role | Name | Max Weekly Hours | Min Rest Between Shifts |
|------|------|--------------------|---------------------------|
| NURSE | Registered Nurse | 40h | 11h |
| DOCTOR | Physician | 48h | 10h |
| TECHNICIAN | Lab Technician | 40h | 11h |
| ADMIN | Administrative Staff | 40h | 12h |

---

## API Reference

### Authentication

| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| POST | /auth/register | - | Create a new user account |
| POST | /auth/login | - | Authenticate and receive a JWT |

### Staff

| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| POST | /staff | Admin | Register a new staff member |
| GET | /staff/{id} | Bearer | Retrieve a staff member with computed role fields |

### Shifts

| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| POST | /shifts | Bearer | Assign a shift - rejects same-day double-booking |
| GET | /shifts/{staff_id} | Bearer | All shifts for a staff member |

### Conflicts & Analytics

| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| GET | /conflicts | Bearer | List schedule conflicts, optional only_active filter |
| PATCH | /conflicts/{id}/resolve | Bearer | Mark a conflict as resolved |
| GET | /analytics/departments | Bearer | NumPy shift-duration statistics |
| GET | /analytics/staff-report | Bearer | Pandas role-grouped staff report |
| GET | /health | - | Record counts for monitoring tools |

---

## Request / Response Examples

**Assign a shift - succeeds**
```json
POST /shifts
{
  "assignment_id": "ASG010",
  "staff_id": "S001",
  "shift_date": "2026-08-20",
  "start_time": "08:00",
  "end_time": "16:00",
  "department": "Cardiology"
}

// Response
{
  "assignment_id": "ASG010",
  "staff_id": "S001",
  "duration_hours": 8.0,
  "department": "Cardiology"
}
```

**Assign a second shift on the same day - rejected**
```json
POST /shifts
{
  "assignment_id": "ASG011",
  "staff_id": "S001",
  "shift_date": "2026-08-20",
  "start_time": "18:00",
  "end_time": "22:00",
  "department": "Emergency"
}

// Response (409)
{
  "detail": "Staff 'S001' already has a shift on 2026-08-20."
}
```

---

## Design Decisions

**Conflict check before write.** The system queries for an existing shift on the same date before inserting anything. If found, the request is rejected with zero database writes — there's nothing to roll back.

**No transaction needed for single writes.** Unlike endpoints that combine multiple dependent writes (an insert, an update, and a conditional insert all needing to succeed together), this endpoint performs exactly one INSERT. Sharing a connection across multiple statements is only necessary when those statements must succeed or fail as a unit — a single write has no such requirement.

**Decimal time conversion for duration.** Shift times are stored as "HH:MM" strings and converted to decimal hours (hour + minute/60) for duration calculations. Overnight shifts crossing midnight are a known, intentionally unhandled edge case in this version.

**Role-based safety thresholds.** Each role carries its own `max_weekly_hours` and `min_rest_hours`, reflecting that a physician's safe scheduling limits differ meaningfully from a nurse's or an administrator's.

---

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Framework | FastAPI |
| Validation | Pydantic v2 |
| Server | Uvicorn |
| Auth | PyJWT (HS256) |
| Hashing | bcrypt |
| Database | SQLite (sqlite3) |
| Analytics | NumPy + Pandas |
| Secrets | python-dotenv |

---

## Getting Started

```bash
git clone https://github.com/volkancelebidev/staff-scheduling-api.git
cd staff-scheduling-api
pip install fastapi uvicorn pydantic bcrypt PyJWT python-dotenv numpy pandas
```

Create `.env` in the project root:

```env
SECRET_KEY=your-secret-key-here
```

```bash
uvicorn main:app --reload
```

| URL | Description |
|-----|-------------|
| http://127.0.0.1:8000/docs | Swagger UI |
| http://127.0.0.1:8000/health | Health check |

---

## Project Structure

```
staff-scheduling-api/
|-- main.py       # Complete API - models, security, conflict detection, analytics
|-- .env          # Secret keys (not committed)
`-- .gitignore
```

---

## Compliance Notes

| Regulation | Controls Applied |
|------------|-------------------|
| GDPR (EU) | Staff names masked in all responses; audit log per access |
| KVKK (Turkey) | Same controls as GDPR |
| HIPAA (US) | Audit trail for every access, bcrypt password storage |

---

## What I Learned

- Detecting and preventing double-booking by checking for an existing record before writing a new one
- Recognising when a shared-connection transaction is unnecessary — a single write has no atomicity requirement to protect
- Converting "HH:MM" time strings into decimal hours for duration calculations
- Structuring role-based business rules (weekly hour limits, rest requirements) as a lookup table rather than hardcoded conditionals
- Distinguishing between endpoint-level field population (like created_at) and fields the client must supply
