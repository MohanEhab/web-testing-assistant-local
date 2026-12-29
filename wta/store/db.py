"""SQLite storage for inspections, progress lines, tester sessions, model calls and events, and for the
Phase 2 records: plan and code versions, approvals, test runs with their progress and results, tester
feedback, drift reports, and repair proposals and decisions.

All the SQL of the app lives in this one module. Each table keeps the whole record as JSON text
(the Pydantic model dumped with `model_dump_json`) plus the few columns the app lists, filters or
sorts by, so a record always comes back exactly as it was stored.

Rules this module enforces:
- A connection lasts for one call, or for one repair transaction on the calling thread.
  No connection is shared between threads.
- Write-ahead logging (WAL) is switched on, so the web pages can read while an inspection writes.
- Inspections are never overwritten or deleted. The only change allowed is finishing a running
  inspection; a rescan or refinement is a new inspection that points at its parent. Two triggers
  make the database itself refuse anything else.
- A model call is never overwritten: saving a call_id that already exists keeps the first one.
- Versions, approvals, results, feedback, drift reports and repair proposals and decisions are only
  ever added: triggers refuse any change or deletion, also the hidden deletion of an INSERT OR
  REPLACE, because every connection switches on recursive triggers. A test run is never deleted and
  can only change while it is queued or running.
- Version numbers are given out by the store inside one `BEGIN IMMEDIATE` transaction, so two
  writers never get the same number: the new version is the latest plus one, and its parent is the
  latest (None for version 1).
- Times are compared as times, not as text: every sortable time is also stored as a normalised UTC
  key, because "08:00:00.5+00:00" and "08:00:00Z" do not sort correctly as plain text.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from wta.models import (
    ArtifactVersion,
    CaseFeedback,
    DriftReport,
    Event,
    Inspection,
    InspectionSummary,
    RemoteScreenGrant,
    ModelCall,
    PlanApproval,
    ProgressLine,
    RepairDecision,
    RepairProposal,
    RunApproval,
    TesterSession,
    TestResult,
    TestRun,
)
from wta.protocols import InvalidInput

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS inspections (
    inspection_id        TEXT PRIMARY KEY,
    url                  TEXT NOT NULL,
    title                TEXT NOT NULL DEFAULT '',
    started_at           TEXT NOT NULL,
    started_key          TEXT NOT NULL,
    status               TEXT NOT NULL,
    element_count        INTEGER NOT NULL DEFAULT 0,
    site_version         TEXT NOT NULL DEFAULT '',
    inspection_pass      INTEGER NOT NULL DEFAULT 1,
    parent_inspection_id TEXT,
    browser_ms           REAL,
    data                 TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS inspections_by_start ON inspections (started_key);

CREATE TRIGGER IF NOT EXISTS inspections_never_deleted
BEFORE DELETE ON inspections
BEGIN
    SELECT RAISE(ABORT, 'inspections are never deleted');
END;

CREATE TRIGGER IF NOT EXISTS inspections_only_finish_running
BEFORE UPDATE ON inspections
WHEN OLD.status <> 'running'
BEGIN
    SELECT RAISE(ABORT, 'only a running inspection can be changed, and only to finish it');
END;

CREATE TABLE IF NOT EXISTS progress_lines (
    line_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    inspection_id TEXT NOT NULL REFERENCES inspections (inspection_id),
    step          TEXT NOT NULL,
    message       TEXT NOT NULL,
    at            TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS progress_by_inspection ON progress_lines (inspection_id, line_id);

CREATE TABLE IF NOT EXISTS tester_sessions (
    inspection_id TEXT PRIMARY KEY REFERENCES inspections (inspection_id),
    updated_at    TEXT NOT NULL,
    data          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_calls (
    call_id       TEXT PRIMARY KEY,
    inspection_id TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    created_key   TEXT NOT NULL,
    request_hash  TEXT NOT NULL,
    has_response  INTEGER NOT NULL,
    data          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS calls_by_hash ON model_calls (request_hash, created_key);
CREATE INDEX IF NOT EXISTS calls_by_time ON model_calls (created_key);
CREATE INDEX IF NOT EXISTS calls_by_last_dispatch ON model_calls (
    julianday(json_extract(data, '$.provider_attempt_times[#-1]'))
);
CREATE INDEX IF NOT EXISTS calls_by_inspection ON model_calls (inspection_id, created_key);

CREATE TABLE IF NOT EXISTS events (
    event_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    inspection_id TEXT,
    kind          TEXT NOT NULL,
    detail        TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS events_by_inspection ON events (inspection_id, event_id);
"""

# The Phase 2 tables. Each record is kept whole in `data`; the other columns are the ones the store
# looks records up, filters or sorts by.
PHASE2_TABLES = """
CREATE TABLE IF NOT EXISTS artifact_versions (
  subject_id TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('plan','code')),
  version INTEGER NOT NULL CHECK (version >= 1), parent_version INTEGER, origin TEXT NOT NULL,
  inspection_id TEXT NOT NULL REFERENCES inspections(inspection_id), content_hash TEXT NOT NULL,
  created_at TEXT NOT NULL, created_key TEXT NOT NULL, data TEXT NOT NULL,
  PRIMARY KEY (subject_id, version));
CREATE INDEX IF NOT EXISTS artifact_versions_by_inspection ON artifact_versions(inspection_id, kind);
CREATE TABLE IF NOT EXISTS plan_approvals (approval_id TEXT PRIMARY KEY, plan_id TEXT NOT NULL,
  version INTEGER NOT NULL, content_hash TEXT NOT NULL, created_key TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS run_approvals (approval_id TEXT PRIMARY KEY, code_id TEXT NOT NULL,
  code_version INTEGER NOT NULL, content_hash TEXT NOT NULL, decision TEXT NOT NULL,
  created_key TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS test_runs (run_id TEXT PRIMARY KEY,
  approval_id TEXT NOT NULL UNIQUE REFERENCES run_approvals(approval_id),
  code_id TEXT NOT NULL, inspection_id TEXT NOT NULL, status TEXT NOT NULL,
  created_key TEXT NOT NULL, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS runs_by_code_time ON test_runs(code_id, created_key);
CREATE TABLE IF NOT EXISTS run_progress (line_id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES test_runs(run_id), step TEXT NOT NULL, message TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS test_results (run_id TEXT NOT NULL REFERENCES test_runs(run_id),
  nodeid TEXT NOT NULL, case_id TEXT, outcome TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (run_id, nodeid));
CREATE TABLE IF NOT EXISTS case_feedback (feedback_id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
  case_id TEXT NOT NULL, created_key TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS drift_reports (report_id TEXT PRIMARY KEY, code_id TEXT NOT NULL,
  new_inspection_id TEXT NOT NULL, created_key TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS repair_proposals (proposal_id TEXT PRIMARY KEY, report_id TEXT NOT NULL,
  member TEXT NOT NULL, attempt INTEGER NOT NULL, data TEXT NOT NULL, UNIQUE (report_id, member, attempt));
CREATE TABLE IF NOT EXISTS repair_decisions (decision_id TEXT PRIMARY KEY, report_id TEXT NOT NULL,
  member TEXT NOT NULL, created_key TEXT NOT NULL, data TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS test_runs_never_deleted BEFORE DELETE ON test_runs BEGIN SELECT RAISE(ABORT,'runs are never deleted'); END;
CREATE TRIGGER IF NOT EXISTS test_runs_only_update_open BEFORE UPDATE ON test_runs
  WHEN OLD.status NOT IN ('queued','running') BEGIN SELECT RAISE(ABORT,'a finished run is never changed'); END;
"""

# The Phase 2 tables whose rows are only ever added. Each gets the same two triggers.
APPEND_ONLY_TABLES = (
    "artifact_versions",
    "plan_approvals",
    "run_approvals",
    "test_results",
    "case_feedback",
    "drift_reports",
    "repair_proposals",
    "repair_decisions",
)

APPEND_ONLY_TRIGGERS = "".join(
    f"CREATE TRIGGER IF NOT EXISTS {table}_never_updated BEFORE UPDATE ON {table} "
    f"BEGIN SELECT RAISE(ABORT,'{table} rows are never changed'); END;\n"
    f"CREATE TRIGGER IF NOT EXISTS {table}_never_deleted BEFORE DELETE ON {table} "
    f"BEGIN SELECT RAISE(ABORT,'{table} rows are never deleted'); END;\n"
    for table in APPEND_ONLY_TABLES
)

SCHEMA = SCHEMA + PHASE2_TABLES + APPEND_ONLY_TRIGGERS

# The fields of a test run that `update_run` never changes.
RUN_FIXED_FIELDS = ("approval_id", "code_id", "inspection_id", "created_at")


def now_iso() -> str:
    """The current UTC time in ISO 8601 with milliseconds, for example 2026-11-12T12:30:00.123Z."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def utc_key(iso_time: str) -> str:
    """A sortable text key for an ISO 8601 time: the same instant in UTC with microseconds.

    A time without a zone is taken as UTC. Text that is not a time is returned unchanged, so a bad
    value is still stored rather than lost.
    """
    try:
        moment = datetime.fromisoformat(iso_time)
    except (TypeError, ValueError):
        log.warning("not an ISO 8601 time, sorted as text: %r", iso_time)
        return iso_time
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")


class Store:
    """All reads and writes of the app's SQLite database.

    The store also implements `protocols.CallHistory` (find_call_by_hash, calls_since and
    save_call), which `wta.services` passes to the model layer.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._repair = threading.local()

    @contextmanager
    def repair_transaction(self) -> Iterator[None]:
        """Lock both parents before checking them and commit the whole repair together.

        The final code check reads the pending versions through this same Store. Other
        threads keep their own connections and see the previous versions until commit.
        """
        try:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                self._repair.connection = conn
                try:
                    yield
                finally:
                    del self._repair.connection
        except sqlite3.Error as error:
            raise InvalidInput(
                "Could not save the repairs. Check that the data folder is writable and has free space, "
                "then try again with this report."
            ) from error

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Join the active repair or open a connection and commit or roll back on exit.

        Recursive triggers are on because SQLite runs the delete triggers for a row that INSERT OR REPLACE
        removes only then; without them, a REPLACE would overwrite a row the never-deleted triggers protect.
        """
        pending = getattr(self._repair, "connection", None)
        if pending is not None:
            # Only the outer repair_transaction owns commit, rollback and close.
            yield pending
            return
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA recursive_triggers = ON")
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        """Create the folder, the tables and the triggers if they are missing, and switch on WAL."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)

    # ----------------------------------------------------------------------------- inspections

    def insert_inspection(self, inspection: Inspection) -> None:
        """Store a new inspection. An inspection_id that already exists raises sqlite3.IntegrityError."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO inspections (
                    inspection_id, url, title, started_at, started_key, status, element_count,
                    site_version, inspection_pass, parent_inspection_id, browser_ms, data
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    inspection.inspection_id,
                    inspection.url,
                    inspection.title,
                    inspection.started_at,
                    utc_key(inspection.started_at),
                    inspection.status,
                    inspection.element_count,
                    inspection.site_version,
                    inspection.inspection_pass,
                    inspection.parent_inspection_id,
                    inspection.browser_ms,
                    inspection.model_dump_json(),
                ),
            )

    def finish_inspection(self, inspection: Inspection) -> None:
        """Replace a running inspection with its finished result.

        Raises ValueError when the stored inspection is missing or no longer running, so a finished
        inspection is never overwritten.
        """
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE inspections
                SET title = ?, status = ?, element_count = ?, site_version = ?, browser_ms = ?, data = ?
                WHERE inspection_id = ? AND status = 'running'
                """,
                (
                    inspection.title,
                    inspection.status,
                    inspection.element_count,
                    inspection.site_version,
                    inspection.browser_ms,
                    inspection.model_dump_json(),
                    inspection.inspection_id,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"inspection {inspection.inspection_id} is not running, so it cannot be finished")

    def get_inspection(self, inspection_id: str) -> Optional[Inspection]:
        with self._connect() as conn:
            row = conn.execute("SELECT data FROM inspections WHERE inspection_id = ?", (inspection_id,)).fetchone()
        return Inspection.model_validate_json(row["data"]) if row else None

    def get_remote_screen_grant(self, inspection_id: str) -> Optional[RemoteScreenGrant]:
        """Read only a running inspection's saved grant. Finished and legacy captures cannot authorize a send."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT json_extract(data, '$.remote_screen_grant') FROM inspections "
                "WHERE inspection_id = ? AND status = 'running'", (inspection_id,),
            ).fetchone()
        return RemoteScreenGrant.model_validate_json(row[0]) if row and row[0] else None

    def list_inspections(self) -> list[InspectionSummary]:
        """Every inspection, newest first, as the short summary the lists show."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT inspection_id, url, title, started_at, status, element_count, site_version,
                       inspection_pass, parent_inspection_id
                FROM inspections
                ORDER BY started_key DESC, rowid DESC
                """
            ).fetchall()
        return [InspectionSummary(**dict(row)) for row in rows]

    def running_inspection_ids(self) -> list[str]:
        """The inspections still marked running, oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT inspection_id FROM inspections WHERE status = 'running' ORDER BY started_key, rowid"
            ).fetchall()
        return [row["inspection_id"] for row in rows]

    def recent_browser_ms(self, limit: int = 20) -> list[float]:
        """The browser times of the most recent inspections that have one, oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT browser_ms FROM inspections
                WHERE browser_ms IS NOT NULL
                ORDER BY started_key DESC, rowid DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [row["browser_ms"] for row in reversed(rows)]

    # ------------------------------------------------------------------------- progress lines

    def add_progress(self, inspection_id: str, line: ProgressLine) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO progress_lines (inspection_id, step, message, at) VALUES (?, ?, ?, ?)",
                (inspection_id, line.step, line.message, line.at),
            )

    def list_progress(self, inspection_id: str) -> list[ProgressLine]:
        """The progress lines of one inspection, oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT step, message, at FROM progress_lines WHERE inspection_id = ? ORDER BY line_id",
                (inspection_id,),
            ).fetchall()
        return [ProgressLine(**dict(row)) for row in rows]

    # ------------------------------------------------------------------------ tester sessions

    def get_session(self, inspection_id: str) -> Optional[TesterSession]:
        with self._connect() as conn:
            row = conn.execute("SELECT data FROM tester_sessions WHERE inspection_id = ?", (inspection_id,)).fetchone()
        return TesterSession.model_validate_json(row["data"]) if row else None

    def save_session(self, session: TesterSession) -> None:
        """Insert or replace the tester's session for one inspection."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tester_sessions (inspection_id, updated_at, data) VALUES (?, ?, ?)
                ON CONFLICT (inspection_id) DO UPDATE SET updated_at = excluded.updated_at, data = excluded.data
                """,
                (session.inspection_id, session.updated_at, session.model_dump_json()),
            )

    # ---------------------------------------------------- model calls (protocols.CallHistory)

    def save_call(self, call: ModelCall) -> None:
        """Store a call. A call_id that already exists is kept as it was and the new one is ignored.

        A call counts as answered, and so can be reused by `find_call_by_hash`, when it holds a
        suggestion (`response`) or a Phase 2 answer (`payload`).
        """
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO model_calls (
                    call_id, inspection_id, created_at, created_key, request_hash, has_response, data
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    call.call_id,
                    call.inspection_id,
                    call.created_at,
                    utc_key(call.created_at),
                    call.request_hash,
                    1 if call.response is not None or call.payload is not None else 0,
                    call.model_dump_json(),
                ),
            )
        if cursor.rowcount == 0:
            log.warning("model call %s is already stored; the stored one is kept", call.call_id)

    def find_call_by_hash(self, request_hash: str) -> Optional[ModelCall]:
        """The newest stored call with this request hash that has a response or a payload, or None."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT data FROM model_calls
                WHERE request_hash = ? AND has_response = 1
                ORDER BY created_key DESC, rowid DESC
                LIMIT 1
                """,
                (request_hash,),
            ).fetchone()
        return ModelCall.model_validate_json(row["data"]) if row else None

    def calls_since(self, since_iso: str) -> list[ModelCall]:
        """Every stored call created at or after this ISO 8601 time, oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT data FROM model_calls WHERE created_key >= ? ORDER BY created_key, rowid",
                (utc_key(since_iso),),
            ).fetchall()
        return [ModelCall.model_validate_json(row["data"]) for row in rows]

    def calls_active_since(self, since_iso: str) -> list[ModelCall]:
        """Include requests that started earlier and retried inside the accounting window."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT data FROM model_calls WHERE created_key >= ?
                   OR julianday(json_extract(data, '$.provider_attempt_times[#-1]')) >= julianday(?)
                   ORDER BY created_key, rowid""", (utc_key(since_iso), since_iso)
            ).fetchall()
        return [ModelCall.model_validate_json(row["data"]) for row in rows]

    def get_call(self, call_id: str) -> Optional[ModelCall]:
        with self._connect() as conn:
            row = conn.execute("SELECT data FROM model_calls WHERE call_id = ?", (call_id,)).fetchone()
        return ModelCall.model_validate_json(row["data"]) if row else None

    def list_calls(self, inspection_id: Optional[str] = None) -> list[ModelCall]:
        """Stored calls, newest first; only one inspection's calls when inspection_id is given."""
        with self._connect() as conn:
            if inspection_id is None:
                rows = conn.execute("SELECT data FROM model_calls ORDER BY created_key DESC, rowid DESC").fetchall()
            else:
                rows = conn.execute(
                    "SELECT data FROM model_calls WHERE inspection_id = ? ORDER BY created_key DESC, rowid DESC",
                    (inspection_id,),
                ).fetchall()
        return [ModelCall.model_validate_json(row["data"]) for row in rows]

    # --------------------------------------------------------------------------------- events

    def add_event(
        self,
        kind: str,
        inspection_id: Optional[str] = None,
        detail: Optional[dict] = None,
    ) -> Event:
        """Record one tester action in the audit trail and return it with its new event_id."""
        created_at = now_iso()
        detail = detail or {}
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO events (inspection_id, kind, detail, created_at) VALUES (?, ?, ?, ?)",
                (inspection_id, kind, json.dumps(detail), created_at),
            )
            event_id = cursor.lastrowid
        return Event(event_id=event_id, inspection_id=inspection_id, kind=kind, detail=detail, created_at=created_at)

    def list_events(self, inspection_id: Optional[str] = None) -> list[Event]:
        """The audit trail, newest first; only one inspection's events when inspection_id is given."""
        with self._connect() as conn:
            if inspection_id is None:
                rows = conn.execute("SELECT * FROM events ORDER BY event_id DESC").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM events WHERE inspection_id = ? ORDER BY event_id DESC", (inspection_id,)
                ).fetchall()
        return [
            Event(
                event_id=row["event_id"],
                inspection_id=row["inspection_id"],
                kind=row["kind"],
                detail=json.loads(row["detail"]),
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def inspection_ids_for_url(self, url: str) -> list[str]:
        """Every inspection of exactly this URL, oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT inspection_id FROM inspections WHERE url = ? ORDER BY started_key, rowid", (url,)
            ).fetchall()
        return [row["inspection_id"] for row in rows]

    # ------------------------------------------------------------------------------- versions

    def add_version(
        self,
        subject_id: str,
        kind: str,
        inspection_id: str,
        origin: str,
        content: dict,
        content_hash: str,
        *,
        call_id: Optional[str] = None,
        note: str = "",
        restored_from: Optional[int] = None,
        expected_parent: Optional[int] = None,
    ) -> ArtifactVersion:
        """Add the next version of a plan or code subject and return it.

        The number is the latest version plus one and the parent is the latest version (None for
        version 1). Both are read and written inside one BEGIN IMMEDIATE transaction, which takes the
        database's write lock first, so two writers never get the same number. When expected_parent is
        given, a caller that read an older version cannot silently overwrite a newer edit. A subject keeps the kind
        of its first version: adding the other kind raises ValueError. An inspection_id that is not
        stored raises sqlite3.IntegrityError.
        """
        with self._connect() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            latest = conn.execute(
                "SELECT kind, version FROM artifact_versions WHERE subject_id = ? ORDER BY version DESC LIMIT 1",
                (subject_id,),
            ).fetchone()
            if expected_parent is not None and (latest["version"] if latest is not None else 0) != expected_parent:
                current = latest["version"] if latest is not None else 0
                raise InvalidInput(f"{subject_id} changed since version {expected_parent}; latest is version {current}")
            if latest is not None and latest["kind"] != kind:
                raise ValueError(f"{subject_id} holds {latest['kind']} versions, so it cannot take a {kind} version")
            created_at = now_iso()
            version = ArtifactVersion(
                subject_id=subject_id,
                kind=kind,  # type: ignore[arg-type]
                version=1 if latest is None else latest["version"] + 1,
                parent_version=None if latest is None else latest["version"],
                origin=origin,  # type: ignore[arg-type]
                inspection_id=inspection_id,
                created_at=created_at,
                content_hash=content_hash,
                content=content,
                call_id=call_id,
                note=note,
                restored_from=restored_from,
            )
            conn.execute(
                """
                INSERT INTO artifact_versions (
                    subject_id, kind, version, parent_version, origin, inspection_id, content_hash,
                    created_at, created_key, data
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    version.subject_id,
                    version.kind,
                    version.version,
                    version.parent_version,
                    version.origin,
                    version.inspection_id,
                    version.content_hash,
                    created_at,
                    utc_key(created_at),
                    version.model_dump_json(),
                ),
            )
        return version

    def get_version(self, subject_id: str, version: Optional[int] = None) -> Optional[ArtifactVersion]:
        """One version of a subject, or its latest when version is None; None when there is no such version."""
        with self._connect() as conn:
            if version is None:
                row = conn.execute(
                    "SELECT data FROM artifact_versions WHERE subject_id = ? ORDER BY version DESC LIMIT 1",
                    (subject_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT data FROM artifact_versions WHERE subject_id = ? AND version = ?", (subject_id, version)
                ).fetchone()
        return ArtifactVersion.model_validate_json(row["data"]) if row else None

    def list_versions(self, subject_id: str) -> list[ArtifactVersion]:
        """Every version of a subject, oldest (version 1) first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT data FROM artifact_versions WHERE subject_id = ? ORDER BY version", (subject_id,)
            ).fetchall()
        return [ArtifactVersion.model_validate_json(row["data"]) for row in rows]

    def list_subjects(self, inspection_id: str, kind: str) -> list[ArtifactVersion]:
        """The latest version of every subject of this kind that has a version for this inspection.

        A subject is listed with its latest version even when that version belongs to a later
        inspection (a repair moves a plan to the rescan), so it shows under both inspections.
        Subjects come oldest first, by the time of their first version.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT latest.data
                FROM artifact_versions AS latest
                JOIN artifact_versions AS first ON first.subject_id = latest.subject_id AND first.version = 1
                WHERE latest.kind = ?
                  AND latest.version = (
                      SELECT MAX(version) FROM artifact_versions WHERE subject_id = latest.subject_id
                  )
                  AND latest.subject_id IN (
                      SELECT subject_id FROM artifact_versions WHERE inspection_id = ? AND kind = ?
                  )
                ORDER BY first.created_key, first.rowid
                """,
                (kind, inspection_id, kind),
            ).fetchall()
        return [ArtifactVersion.model_validate_json(row["data"]) for row in rows]

    # ------------------------------------------------------------------------------ approvals

    def add_plan_approval(self, approval: PlanApproval) -> None:
        """Store a plan approval. An approval_id that already exists raises sqlite3.IntegrityError."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO plan_approvals (approval_id, plan_id, version, content_hash, created_key, data)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    approval.approval_id,
                    approval.plan_id,
                    approval.version,
                    approval.content_hash,
                    utc_key(approval.approved_at),
                    approval.model_dump_json(),
                ),
            )

    def latest_plan_approval(self, plan_id: str) -> Optional[PlanApproval]:
        """The most recent approval of any version of this plan, or None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT data FROM plan_approvals WHERE plan_id = ? ORDER BY created_key DESC, rowid DESC LIMIT 1",
                (plan_id,),
            ).fetchone()
        return PlanApproval.model_validate_json(row["data"]) if row else None

    def add_run_approval(self, approval: RunApproval) -> None:
        """Store a run approval or refusal. An approval_id that already exists raises sqlite3.IntegrityError."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO run_approvals (approval_id, code_id, code_version, content_hash, decision, created_key,"
                " data) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    approval.approval_id,
                    approval.code_id,
                    approval.code_version,
                    approval.content_hash,
                    approval.decision,
                    utc_key(approval.decided_at),
                    approval.model_dump_json(),
                ),
            )

    def get_run_approval(self, approval_id: str) -> Optional[RunApproval]:
        with self._connect() as conn:
            row = conn.execute("SELECT data FROM run_approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        return RunApproval.model_validate_json(row["data"]) if row else None

    # ----------------------------------------------------------------------------------- runs

    def insert_run(self, run: TestRun) -> None:
        """Store a new run. Its approval must be stored and must not have a run yet (sqlite3.IntegrityError)."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO test_runs (run_id, approval_id, code_id, inspection_id, status, created_key, data)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    run.run_id,
                    run.approval_id,
                    run.code_id,
                    run.inspection_id,
                    run.status,
                    utc_key(run.created_at),
                    run.model_dump_json(),
                ),
            )

    def update_run(self, run: TestRun) -> None:
        """Replace a queued or running run with its new state.

        A run that is not stored raises ValueError, and so does a run whose approval_id, code_id,
        inspection_id or created_at differs from the stored run's: those tie the run to its one
        approval and are the columns `list_runs` filters on, so an update never changes them. A
        finished run (done, failed or timed_out) is refused by the database with
        sqlite3.IntegrityError, so it is never overwritten.
        """
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT data FROM test_runs WHERE run_id = ?", (run.run_id,)).fetchone()
            if row is None:
                raise ValueError(f"run {run.run_id} is not stored, so it cannot be updated")
            stored = TestRun.model_validate_json(row["data"])
            changed = [name for name in RUN_FIXED_FIELDS if getattr(run, name) != getattr(stored, name)]
            if changed:
                raise ValueError(f"run {run.run_id} keeps its {', '.join(changed)}; an update changes only its state")
            conn.execute(
                "UPDATE test_runs SET status = ?, data = ? WHERE run_id = ?",
                (run.status, run.model_dump_json(), run.run_id),
            )

    def get_run(self, run_id: str) -> Optional[TestRun]:
        with self._connect() as conn:
            row = conn.execute("SELECT data FROM test_runs WHERE run_id = ?", (run_id,)).fetchone()
        return TestRun.model_validate_json(row["data"]) if row else None

    def list_runs(self, code_id: Optional[str] = None, inspection_id: Optional[str] = None) -> list[TestRun]:
        """Stored runs, newest first; only those of this code and, or, this inspection when given."""
        conditions: list[str] = []
        values: list[str] = []
        if code_id is not None:
            conditions.append("code_id = ?")
            values.append(code_id)
        if inspection_id is not None:
            conditions.append("inspection_id = ?")
            values.append(inspection_id)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT data FROM test_runs {where} ORDER BY created_key DESC, rowid DESC", values
            ).fetchall()
        return [TestRun.model_validate_json(row["data"]) for row in rows]

    def recent_runs_for_code(self, code_id: str, limit: int) -> list[TestRun]:
        """Read only the newest requested run records for the repeat investigation."""
        if limit < 1:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT data FROM test_runs WHERE code_id = ? ORDER BY created_key DESC, rowid DESC LIMIT ?",
                (code_id, limit),
            ).fetchall()
        return [TestRun.model_validate_json(row["data"]) for row in rows]

    def open_run_ids(self) -> list[str]:
        """The runs still queued or running, oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT run_id FROM test_runs WHERE status IN ('queued', 'running') ORDER BY created_key, rowid"
            ).fetchall()
        return [row["run_id"] for row in rows]

    def add_run_progress(self, run_id: str, line: ProgressLine) -> None:
        """Add one progress line to a stored run (an unknown run_id raises sqlite3.IntegrityError)."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO run_progress (run_id, step, message, at) VALUES (?, ?, ?, ?)",
                (run_id, line.step, line.message, line.at),
            )

    def list_run_progress(self, run_id: str) -> list[ProgressLine]:
        """The progress lines of one run, oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT step, message, at FROM run_progress WHERE run_id = ? ORDER BY line_id", (run_id,)
            ).fetchall()
        return [ProgressLine(**dict(row)) for row in rows]

    def add_results(self, results: list[TestResult]) -> None:
        """Store the results of a run in one transaction: all of them, or none when one is refused."""
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO test_results (run_id, nodeid, case_id, outcome, data) VALUES (?, ?, ?, ?, ?)",
                [(r.run_id, r.nodeid, r.case_id, r.outcome, r.model_dump_json()) for r in results],
            )

    def list_results(self, run_id: str) -> list[TestResult]:
        """The results of one run, in the order they were stored."""
        with self._connect() as conn:
            rows = conn.execute("SELECT data FROM test_results WHERE run_id = ? ORDER BY rowid", (run_id,)).fetchall()
        return [TestResult.model_validate_json(row["data"]) for row in rows]

    def add_feedback(self, feedback: CaseFeedback) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO case_feedback (feedback_id, run_id, case_id, created_key, data) VALUES (?, ?, ?, ?, ?)",
                (
                    feedback.feedback_id,
                    feedback.run_id,
                    feedback.case_id,
                    utc_key(feedback.created_at),
                    feedback.model_dump_json(),
                ),
            )

    def list_feedback(self, run_id: str) -> list[CaseFeedback]:
        """The tester's feedback on one run, oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT data FROM case_feedback WHERE run_id = ? ORDER BY created_key, rowid", (run_id,)
            ).fetchall()
        return [CaseFeedback.model_validate_json(row["data"]) for row in rows]

    # ---------------------------------------------------------------------------- maintenance

    def add_drift_report(self, report: DriftReport) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO drift_reports (report_id, code_id, new_inspection_id, created_key, data)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    report.report_id,
                    report.code_id,
                    report.new_inspection_id,
                    utc_key(report.created_at),
                    report.model_dump_json(),
                ),
            )

    def get_drift_report(self, report_id: str) -> Optional[DriftReport]:
        with self._connect() as conn:
            row = conn.execute("SELECT data FROM drift_reports WHERE report_id = ?", (report_id,)).fetchone()
        return DriftReport.model_validate_json(row["data"]) if row else None

    def latest_drift_report(self, code_id: str) -> Optional[DriftReport]:
        """The most recent drift report of this code, or None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT data FROM drift_reports WHERE code_id = ? ORDER BY created_key DESC, rowid DESC LIMIT 1",
                (code_id,),
            ).fetchone()
        return DriftReport.model_validate_json(row["data"]) if row else None

    def add_repair_proposal(self, proposal: RepairProposal) -> None:
        """Store a proposal. A second proposal for the same report, member and attempt raises sqlite3.IntegrityError."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO repair_proposals (proposal_id, report_id, member, attempt, data) VALUES (?, ?, ?, ?, ?)",
                (proposal.proposal_id, proposal.report_id, proposal.member, proposal.attempt, proposal.model_dump_json()),
            )

    def get_repair_proposal(self, proposal_id: str) -> Optional[RepairProposal]:
        """One saved proposal by its stable ID, or None when no such proposal exists."""
        with self._connect() as conn:
            row = conn.execute("SELECT data FROM repair_proposals WHERE proposal_id = ?", (proposal_id,)).fetchone()
        return RepairProposal.model_validate_json(row["data"]) if row else None

    def list_repair_proposals(self, report_id: str) -> list[RepairProposal]:
        """The proposals of one drift report, in the order they were stored."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT data FROM repair_proposals WHERE report_id = ? ORDER BY rowid", (report_id,)
            ).fetchall()
        return [RepairProposal.model_validate_json(row["data"]) for row in rows]

    def add_repair_decision(self, decision: RepairDecision) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO repair_decisions (decision_id, report_id, member, created_key, data) VALUES (?, ?, ?, ?, ?)",
                (
                    decision.decision_id,
                    decision.report_id,
                    decision.member,
                    utc_key(decision.decided_at),
                    decision.model_dump_json(),
                ),
            )

    def list_repair_decisions(self, report_id: str) -> list[RepairDecision]:
        """The tester's repair decisions of one drift report, oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT data FROM repair_decisions WHERE report_id = ? ORDER BY created_key, rowid", (report_id,)
            ).fetchall()
        return [RepairDecision.model_validate_json(row["data"]) for row in rows]
