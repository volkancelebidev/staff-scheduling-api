"""
main.py — Hospital Staff Scheduling API
 
A production-style shift scheduling and conflict-detection system built
with FastAPI. Automatically detects double-booking conflicts and flags
staff members whose weekly scheduled hours exceed role-based safety limits.
 
Core capability: when a shift is assigned, the system checks whether the
staff member already has a shift on that date, rejecting the assignment
outright if so — preventing the same person from being scheduled twice
on the same day.
 
Run:
    uvicorn main:app --reload
 
Explore:
    http://127.0.0.1:8000/docs
"""

import os
import re
import time
import sqlite3
import logging
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv

import bcrypt
import jwt
import numpy as np
import pandas as pd
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

load_dotenv()

logging.basicConfig(
    level  = logging.INFO,
    format = "%(asctime)s [%(levelname)s] %(message)s",
    datefmt= "%H:%M:%S",
)
logger = logging.getLogger(__name__)

audit_logger = logging.getLogger("audit")
audit_handler= logging.StreamHandler()
audit_handler.setFormatter(logging.Formatter(
    "%(asctime)s [AUDIT] %(message)s", datefmt="%Y-%m-%d %H:%M:%S",
))
audit_logger.addHandler(audit_handler)
audit_logger.setLevel(logging.INFO)

SECRET_KEY = os.getenv("SECRET_KEY", "staff_scheduling_secret")
ALGORITHM  = "HS256"
DB_PATH    = "staff_scheduling.db"

if not SECRET_KEY:
    raise ValueError("SECRET_KEY is not set. Add it to your .env file.")

app = FastAPI(
    title       = "Hospital Staff Scheduling API",
    description = "Shift scheduling, conflict detection, and weekly hours tracking.",
    version     = "1.0.0",
)
bearer = HTTPBearer()


# ---------------------------------------------------------------------------
# Database — Context Manager
# ---------------------------------------------------------------------------

class DatabaseConnection:
    """Managed SQLite connection with automatic commit/rollback/close."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self.conn    = None

    def __enter__(self) -> sqlite3.Connection:
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if exc_type:
            self.conn.rollback()
            logger.error("Transaction rolled back: %s", exc)
        else:
            self.conn.commit()
        self.conn.close()

def init_db() -> None:
    """Create the four-table staff scheduling schema if it does not already exist."""
    with DatabaseConnection(DB_PATH) as conn:
        conn.executescript("""
            PRAGMA foreign_keys = ON;
            
            CREATE TABLE IF NOT EXISTS users (
                user_id       TEXT PRIMARY KEY,
                username      TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role          TEXT NOT NULL DEFAULT 'staff');
                
            CREATE TABLE IF NOT EXISTS staff (
                staff_id         TEXT PRIMARY KEY,
                name             TEXT NOT NULL,
                role             TEXT NOT NULL,
                max_weekly_hours REAL NOT NULL DEFAULT 40,
                hired_at         TEXT NOT NULL);
                
            CREATE TABLE IF NOT EXISTS shift_assignments (
                assignment_id TEXT PRIMARY KEY,
                staff_id      TEXT NOT NULL REFERENCES staff(staff_id),
                shift_date    TEXT NOT NULL,
                start_time    TEXT NOT NULL,
                end_time      TEXT NOT NULL,
                department    TEXT NOT NULL,
                created_at    TEXT NOT NULL);
                
            CREATE TABLE IF NOT EXISTS schedule_conflicts (
                conflict_id TEXT PRIMARY KEY,
                staff_id    TEXT NOT NULL REFERENCES staff(staff_id),
                reason      TEXT NOT NULL,
                is_resolved INTEGER NOT NULL DEFAULT 0,
                created_at  TEXT NOT NULL);""")

init_db()


# ---------------------------------------------------------------------------
# Hospital constants
# ---------------------------------------------------------------------------
# STAFF_ROLES mirrors real hospital staffing policy. max_weekly_hours is
# the role-based safety ceiling, and min_rest_hours is the minimum time
# required between two shifts for that role.

STAFF_ROLES = {
    "NURSE": {"name": "Registered Nurse", "max_weekly_hours": 40, "min_rest_hours": 11},
    "DOCTOR": {"name": "Physician", "max_weekly_hours": 48, "min_rest_hours": 10},
    "TECHNICIAN": {"name": "Lab Technician", "max_weekly_hours": 40, "min_rest_hours": 11},
    "ADMIN": {"name": "Administrative Staff", "max_weekly_hours": 40, "min_rest_hours": 12},
}

def check_weekly_hours_status(role: str, scheduled_hours: float) -> str:
    """Classify a staff member's scheduled weekly hours against their role's limit.
 
    "is not None" is used rather than a plain truthiness check because
    max_weekly_hours could in principle be 0 for some role — a plain
    "if max_hours:" would incorrectly skip the check when the threshold
    itself is zero (0 is falsy in Python).
 
    Args:
        role:            Key into STAFF_ROLES (e.g. "NURSE").
        scheduled_hours: Total hours scheduled for the week.
 
    Returns:
        "Exceeded" if above the role's weekly limit,
        "Safe"     if within the limit,
        "Unknown"  if role is not recognised.
    """
    role_info = STAFF_ROLES.get(role)
    if not role_info:
        return "Unknown"

    max_hours = role_info.get("max_weekly_hours")
    if max_hours is not None and scheduled_hours > max_hours:
        return "Exceeded"

    return "Safe"


def get_role_name(role: str) -> str:
    """Return the human-readable name for a role code.
 
    The chained .get() calls return a safe default at each step: an
    unknown role yields {} (not None, so the next .get() doesn't raise),
    and a missing "name" key yields "Unknown Role".
    """
    return STAFF_ROLES.get(role, {}).get("name", "Unknown Role")

def count_records(table: str) -> int:
    """Return the row count for a given table."""
    with DatabaseConnection(DB_PATH) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


# ---------------------------------------------------------------------------
# OOP — Domain models
# ---------------------------------------------------------------------------

class StaffMember:
    """A hospital staff member."""

    def __init__(self, staff_id: str, name: str, role: str, max_weekly_hours: float = 40) -> None:
        self.staff_id         = staff_id
        self.name             = name
        self.role             = role
        self.max_weekly_hours = max_weekly_hours

    @property
    def role_name(self) -> str:
        """This staff member's human-readable role name."""
        return get_role_name(self.role)

    @property
    def min_rest_hours(self) -> float:
        """Minimum required rest between shifts, based on role."""
        return STAFF_ROLES.get(self.role, {}).get("min_rest_hours", 8)

    @classmethod
    def from_dict(cls, data: dict) -> "StaffMember":
        """Build a StaffMember from a database row or API payload."""
        return cls(
            staff_id         = data["staff_id"],
            name             = data["name"],
            role             = data["role"],
            max_weekly_hours = data.get("max_weekly_hours", 40),
        )

    def __repr__(self) -> str:
        return f"StaffMember(id={self.staff_id!r}, name={self.name!r}, role={self.role!r})"


@dataclass
class ShiftAssignment:
    """A shift assigned to a staff member."""
    assignment_id : str
    staff_id      : str
    shift_date    : str
    start_time    : str  # "HH:MM" format, e.g. "08:00"
    end_time      : str
    department    : str
    created_at    : str = ""

    @property
    def duration_hours(self) -> float:
        """Compute the shift's duration in decimal hours.
 
        Splits each "HH:MM" string and converts it to decimal hours
        (hour + minute/60). Note: overnight shifts crossing midnight
        are an unhandled edge case — this calculation assumes the
        shift occurs entirely within a single day.
        """
        start_parts = self.start_time.split(":")
        start_hour  = int(start_parts[0])
        start_min   = int(start_parts[1])

        end_parts   = self.end_time.split(":")
        end_hour    = int(end_parts[0])
        end_min     = int(end_parts[1])

        start_total = start_hour + (start_min / 60)
        end_total   = end_hour + (end_min / 60)

        return round(float(end_total - start_total), 2)


@dataclass
class ScheduleConflict:
    """A detected scheduling conflict or policy violation."""
    conflict_id : str
    staff_id    : str
    reason      : str
    is_resolved : bool = False
    created_at  : str = ""

    def resolve(self) -> None:
        """Mark this conflict as resolved."""
        self.is_resolved = True


def create_hours_conflict(staff: StaffMember, weekly_hours: float) -> ScheduleConflict | None:
    """Build a ScheduleConflict if weekly hours exceed the role's limit, else return None.
 
    Args:
        staff:        The staff member to evaluate.
        weekly_hours: Total hours scheduled for the week.
 
    Returns:
        A ScheduleConflict instance, or None if hours are within limits.
    """
    status = check_weekly_hours_status(staff.role, weekly_hours)
    if status != "Exceeded":
        return None

    conflict_id = f"CONF-{staff.staff_id}"
    reason = (f"{staff.name} scheduled for {weekly_hours}h this week, "
              f"exceeding the {staff.max_weekly_hours}h limit for {staff.role_name}")


    return ScheduleConflict(
        conflict_id = conflict_id,
        staff_id    = staff.staff_id,
        reason      = reason,
        created_at  = datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )


# ---------------------------------------------------------------------------
# Security — Password hashing
# ---------------------------------------------------------------------------

def hash_password(password: str) -> bytes:
    """Hash a plain-text password with bcrypt. Called at registration only."""
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt())

def verify_password(plain: str, hashed: bytes) -> bool:
    """Compare a plain-text attempt against a stored bcrypt hash."""
    return bcrypt.checkpw(plain.encode("utf-8"), hashed)

def create_token(user_id: str, role: str) -> str:
    """Issue a signed JWT valid for 24 hours."""
    payload = {
        "user_id" : user_id,
        "role"    : role,
        "exp"     : datetime.now(timezone.utc) + timedelta(hours=24),
        "iat"     : datetime.now(timezone.utc),
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)

def mask_name(name: str) -> str:
    """Reduce a full name to initials, e.g. 'Sarah Mitchell' -> 'S.M.'"""
    if not name:
        return "***"
    parts = name.split()
    return "".join(part[0] + "." for part in parts)

def sanitize_staff(staff: dict) -> dict:
    """Mask the staff member's name and strip password_hash before any response."""
    safe = staff.copy()
    if safe.get("name"):
        safe["name"] = mask_name(safe["name"])
    safe.pop("password_hash", None)
    return safe

def log_audit(user_id: str, action: str, resource: str, success: bool) -> None:
    """Record a security-relevant event to the audit log."""
    status_str = "SUCCESS" if success else "FAILED"
    audit_logger.info(
        "user=%s action=%s resource=%s status=%s",
        user_id, action, resource, status_str,
    )


# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------

@app.middleware("http")
async def log_requests(request: Request, call_next):
    """Log method, path, status code, and latency for every request."""
    start    = time.time()
    response = await call_next(request)
    elapsed  = time.time() - start
    logger.info(
        "%s %s -> %d (%.3fs)",
        request.method, request.url.path, response.status_code, elapsed,
    )
    return response


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class UserCreate(BaseModel):
    user_id : str
    username: str
    password: str
    role    : str = "staff"

class UserLogin(BaseModel):
    username: str
    password: str

class StaffCreate(BaseModel):
    staff_id        : str
    name            : str
    role            : str
    max_weekly_hours: float = Field(default=40, gt=0)

class ShiftAssignmentCreate(BaseModel):
    """created_at is intentionally absent — it's populated inside the
    endpoint via datetime.now(), not supplied by the client."""
    assignment_id: str
    staff_id     : str
    shift_date   : str
    start_time   : str
    end_time     : str
    department   : str

class StaffResponse(BaseModel):
    """role_name and min_rest_hours are absent from the database — they
    are computed from StaffMember.@property and attached manually."""
    staff_id        : str
    name            : str
    role            : str
    role_name       : str = ""
    max_weekly_hours: float
    min_rest_hours  : float = 0.0

class ShiftAssignmentResponse(BaseModel):
    assignment_id : str
    staff_id      : str
    shift_date    : str
    start_time    : str
    end_time      : str
    department    : str
    duration_hours: float = 0.0

class ScheduleConflictResponse(BaseModel):
    conflict_id: str
    staff_id   : str
    reason     : str
    is_resolved: bool
    created_at : str

class TokenResponse(BaseModel):
    access_token: str
    token_type  : str = "bearer"
    role        : str



# ---------------------------------------------------------------------------
# Analytics — NumPy + Pandas
# ---------------------------------------------------------------------------

def numpy_department_analysis(assignments: list[dict]) -> dict:
    """Compute shift-duration statistics across all assignments.
 
    Args:
        assignments: Shift assignment records.
 
    Returns:
        Dict of summary statistics and a count of long shifts (>=10h).
    """
    if not assignments:
        return {}

    durations = []
    for a in assignments:
        start_h = int(a["start_time"].split(":")[0])
        end_h   = int(a["end_time"].split(":")[0])
        durations.append(end_h - start_h)

    durations_arr   = np.array(durations)
    long_shift_mask = durations_arr >= 10

    return {
        "total_shifts"    : len(assignments),
        "avg_duration"    : round(float(np.mean(durations_arr)), 2),
        "long_shift_mask" : int(np.sum(long_shift_mask)),   
    }


def numpy_hours_analysis(staff_hours: list[dict]) -> dict:
    """Compute vectorized weekly-hours statistics across all staff.
 
    Args:
        staff_hours: Records with staff_id, role, and weekly_hours.
 
    Returns:
        Dict of summary statistics and a count of overworked staff (>45h).
    """
    if not staff_hours:
        return {}

    weekly_hours    = np.array([s["weekly_hours"] for s in staff_hours])
    overworked_mask = weekly_hours > 45

    return {
        "total_staff"      : len(staff_hours),
        "avg_weekly_hours" : round(float(np.mean(weekly_hours)), 2),
        "max_weekly_hours" : int(np.max(weekly_hours)),
        "overworked_count" : int(np.sum(overworked_mask)),
    }

def pandas_staff_report(staff_list: list[dict], conflicts: list[dict]) -> dict:
    """Group staff by role and summarise unresolved conflicts.
 
    Args:
        staff_list: Staff records to group.
        conflicts:  Conflict records to summarise.
 
    Returns:
        Dict with role distribution and unresolved conflict count.
    """
    if not staff_list:
        return {}

    df = pd.DataFrame(staff_list)
    result = {
        "total_staff"      : len(df),
        "role_distribution": df["role"].value_counts().to_dict(),
    }

    if conflicts:
        df_conflicts = pd.DataFrame(conflicts)
        result["unresolved_conflicts"] = int((df_conflicts["is_resolved"] == 0).sum())

    df.to_csv("staff_report.csv", index=False)
    return result


# ---------------------------------------------------------------------------
# Dependency injection — JWT
# ---------------------------------------------------------------------------


def verift_token(credentials: HTTPAuthorizationCredentials = Depends(bearer)) -> dict:
    """Validate the JWT from the Authorization header and return its payload."""
    try:
        return jwt.decode(credentials.credentials, SECRET_KEY, algorithms=[ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token has expired.")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token.")

def require_admin(payload: dict = Depends(verift_token)) -> dict:
    """Extend verify_token with a role check for admin-only endpoints."""
    if payload.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Only admins can perform this action.")
    return payload



# ---------------------------------------------------------------------------
# Routes — Authentication
# ---------------------------------------------------------------------------

@app.post("/auth/register", status_code=status.HTTP_201_CREATED)
def register(user: UserCreate):
    """Register a new user account with a hashed password."""
    if len(user.password) < 8:
        raise HTTPException(status_code=422, detail="Password must be at least 8 characters.")

    hashed = hash_password(user.password)

    with DatabaseConnection(DB_PATH) as conn:
        try:
            conn.execute(
                "INSERT INTO users (user_id, username, password_hash, role) VALUES (?, ?, ?, ?)",
                (user.user_id, user.username, hashed, user.role),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail=f"Username {user.username!r} already exists.")

    log_audit(user.user_id, "REGISTER", "auth", True)
    return {"message": f"User {user.username!r} registered successfully."}

@app.post("/auth/login", response_model=TokenResponse)
def login(credentials: UserLogin):
    """Authenticate a user and return a signed JWT."""
    with DatabaseConnection(DB_PATH) as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE username = ?", (credentials.username,)
        ).fetchone()

    if not row or not verify_password(credentials.password, row["password_hash"]):
        log_audit("unknown", "LOGIN", f"user:{credentials.username}", False)
        raise HTTPException(status_code=401, detail="Invalid credentials.")

    token = create_token(row["user_id"], row["role"])
    log_audit(row["user_id"], "LOGIN", f"uer:{credentials.username}", True)
    return TokenResponse(access_token=token, role=row["role"])



# ---------------------------------------------------------------------------
# Routes — Staff
# ---------------------------------------------------------------------------

@app.post("/staff", response_model=StaffResponse, status_code=status.HTTP_201_CREATED)
def create_staff(staff: StaffCreate, payload: dict = Depends(require_admin)):
    """Register a new staff member. Restricted to admin role."""
    with DatabaseConnection(DB_PATH) as conn:
        try:
            conn.execute(
                "INSERT INTO staff (staff_id, name, role, max_weekly_hours, hired_at) VALUES (?, ?, ?, ?, ?)",
                (staff.staff_id, staff.name, staff.role, staff.max_weekly_hours,
                 datetime.now().strftime("%Y-%m-%s")),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409, detail=f"Staff {staff.staff_id!r} already exists.")

    staff_obj = StaffMember(
        staff_id = staff.staff_id, name        = staff.name,
        role     = staff.role, max_weekly_hours= staff.max_weekly_hours
    )

    log_audit(payload["user_id"], "CREATE_STAFF", f"staff:{staff.staff_id}", True)

    return {
        "staff_id"        : staff_obj.staff_id,
        "name"            : staff_obj.name,
        "role"            : staff_obj.role,
        "role_name"       : staff_obj.role_name,
        "max_weekly_hours": staff_obj.max_weekly_hours,
        "min_rest_hours"  : staff_obj.min_rest_hours,
    }

@app.get("/staff/{staff_id}", response_model=StaffResponse)
def get_staff(staff_id: str, payload: dict = Depends(verift_token)):
    """Retrieve a single staff member with computed role fields."""
    with DatabaseConnection(DB_PATH) as conn:
        row = conn.execute(
            "SELECT * FROM staff WHERE staff_id = ?", (staff_id,)
        ).fetchone()

    if not row:
        raise HTTPException(status_code=404, detail=f"Staff {staff_id!r} not found.")

    staff_obj = StaffMember(**dict(row))
    log_audit(payload["user_id"], "READ_STAFF", f"staff:{staff_id}", True)
    return {
        **dict(row),
        "role_name"     : staff_obj.role_name,
        "min_rest_hours": staff_obj.min_rest_hours,
    }


# ---------------------------------------------------------------------------
# Routes — Shift Assignments (with conflict detection)
# ---------------------------------------------------------------------------

@app.post("/shifts", response_model=ShiftAssignmentResponse, status_code=status.HTTP_201_CREATED)
def create_shift_assignment(shift: ShiftAssignmentCreate, payload: dict = Depends(verift_token)):
    """Create a shift assignment, rejecting it if the staff member is already
    scheduled on that date.
 
    This endpoint performs a single INSERT, so no shared-connection
    transaction is needed here — that pattern only applies when multiple
    dependent writes must succeed or fail together (as in the claims
    endpoint of a related project, which combines an insert, an update,
    and a conditional insert in one transaction).
    """
    with DatabaseConnection(DB_PATH) as conn:
        row = conn.execute(
            "SELECT * FROM staff WHERE staff_id = ?", (shift.staff_id,)
        ).fetchone()

        if not row:
            raise HTTPException(status_code=404, detail=f"Staff {shift.staff_id!r} not found.")

        existing_shift = conn.execute(
            "SELECT * FROM shift_assignments WHERE staff_id = ? AND shift_date = ?",
            (shift.staff_id, shift.shift_date),
        ).fetchone()

        if existing_shift:
            raise HTTPException(status_code=409, detail=f"Staff {shift.staff_id!r} already has a shift on {shift.shift_date}.")

        conn.execute(
            "INSERT INTO shift_assignments (assignment_id, staff_id, shift_date, start_time, end_time, department, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (shift.assignment_id, shift.staff_id, shift.shift_date, shift.start_time,
             shift.end_time, shift.department, datetime.now().strftime("%Y-%m-%d")),
        )

    shift_obj = ShiftAssignment(
        assignment_id = shift.assignment_id,
        staff_id      = shift.staff_id,
        shift_date    = shift.shift_date,
        start_time    = shift.start_time,
        end_time      = shift.end_time,
        department    = shift.department, 
    )

    log_audit(payload["user_id"], "CREATE_SHIFT", f"shift:{shift.assignment_id}", True)

    return {
        "assignment_id" : shift_obj.assignment_id,
        "staff_id"      : shift_obj.staff_id,
        "shift_date"    : shift_obj.shift_date,
        "start_time"    : shift_obj.start_time,
        "end_time"      : shift_obj.end_time,
        "department"    : shift_obj.department,
        "duration_hours": shift_obj.duration_hours,
    }

@app.get("/shifts/{staff_id}", response_model=list[ShiftAssignmentResponse])
def get_staff_shifts(staff_id: str, payload: dict = Depends(verift_token)):
    """Return all shifts assigned to a staff member, newest first."""
    with DatabaseConnection(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT * FROM shift_assignments WHERE staff_id = ? ORDER BY shift_date DESC",
            (staff_id,),
        ).fetchall()

    result = []
    for row in rows:
        d = dict(row)
        shift_obj = ShiftAssignment(**d)
        d["duration_hours"] = shift_obj.duration_hours
        result.append(d)

    return result


# ---------------------------------------------------------------------------
# Routes — Schedule Conflicts
# ---------------------------------------------------------------------------

@app.get("/conflicts", response_model=list[ScheduleConflictResponse])
def list_conflicts(only_active: bool = False, payload: dict = Depends(verift_token)):
    """List schedule conflicts, optionally filtered to unresolved only."""
    with DatabaseConnection(DB_PATH) as conn:
        if only_active:
            rows = conn.execute(
                "SELECT * FROM schedule_conflicts WHERE is_resolved = 0 ORDER BY created_at DESC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM schedule_conflicts ORDER BY created_at DESC"
            ).fetchall()
    return [dict(row) for row in rows]

@app.patch("/conflicts/{conflict_id}/resolve")
def resolve_conflict(conflict_id: str, payload: dict = Depends(verift_token)):
    """Mark a schedule conflict as resolved."""
    with DatabaseConnection(DB_PATH) as conn:
        result = conn.execute(
            "UPDATE schedule_conflicts SET is_resolved = 1 WHERE conflict_id = ?",
            (conflict_id,)
        )

    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail=f"Conflict {conflict_id!r} not found.")
    log_audit(payload["user_id"], "RESOLVE_CONFLICT", f"conflict:{conflict_id}", True)
    return {"message": f"Conflict {conflict_id!r} resolved."}


# ---------------------------------------------------------------------------
# Routes — Analytics
# ---------------------------------------------------------------------------

@app.get("/analytics/departments")
def get_department_analytics(payload: dict = Depends(verift_token)):
    """Return NumPy shift-duration statistics."""
    with DatabaseConnection(DB_PATH) as conn:
        rows = conn.execute("SELECT * FROM shift_assignments").fetchall()
    assignments = [dict(row) for row in rows]
    if not assignments:
        return {"message": "No shifts found."}
    return numpy_department_analysis(assignments)

@app.get("/analytics/staff-report")
def get_staff_report(payload: dict = Depends(verift_token)):
    """Return the Pandas role-grouped staff report."""
    with DatabaseConnection(DB_PATH) as conn:
        staff_rows = conn.execute("SELECT * FROM staff").fetchall()
        conflict_rows = conn.execute("SELECT * FROM schedule_conflicts").fetchall()
    staff_list = [dict(row) for row in staff_rows]
    conflicts  = [dict(row) for row in conflict_rows]
    if not staff_list:
        return {"message": "No staff found."}
    return pandas_staff_report(staff_list, conflicts)


# ---------------------------------------------------------------------------
# Routes — System
# ---------------------------------------------------------------------------

@app.get("/health")
def health_check():
    """Return record counts for monitoring tools. Intentionally unauthenticated."""
    with DatabaseConnection(DB_PATH) as conn:
        counts = {
            "users"             : conn.execute("SELECT COUNT(*) FROM users").fetchone()[0],
            "staff"             : conn.execute("SELECT COUNT(*) FROM staff").fetchone()[0],
            "shift_assignments" : conn.execute("SELECT COUNT(*) FROM shift_assignments").fetchone()[0],
            "schedule_conflicts": conn.execute("SELECT COUNT(*) FROM schedule_conflicts").fetchone()[0],
        }

    return {
        "status"       : "healthy",
        "generated_at" : datetime.now().strftime("%Y-%m-%d %H:%M"),
        "counts"       : counts,
        "version"      : "1.0.0",
    }
     

