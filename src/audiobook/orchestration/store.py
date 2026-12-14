from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from audiobook.domain.chapters import ordered_chapter_ids
from audiobook.domain.models import Publication
from audiobook.orchestration.diagnostics import failure_details


def _now() -> str:
    return datetime.now(UTC).isoformat()


class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self.connect() as connection:
            connection.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA foreign_keys=ON;
                CREATE TABLE IF NOT EXISTS publications (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    authors_json TEXT NOT NULL,
                    doi TEXT,
                    ir_path TEXT NOT NULL,
                    source_sha256 TEXT NOT NULL,
                    imported_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    publication_id TEXT NOT NULL,
                    section_id TEXT,
                    stage TEXT NOT NULL,
                    status TEXT NOT NULL,
                    progress REAL NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT '',
                    estimated_cost_usd REAL NOT NULL DEFAULT 0,
                    actual_cost_usd REAL NOT NULL DEFAULT 0,
                    output_path TEXT,
                    error TEXT,
                    paused INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(publication_id) REFERENCES publications(id)
                );
                CREATE TABLE IF NOT EXISTS activity (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    publication_id TEXT,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS diagnostics (
                    id TEXT PRIMARY KEY,
                    operation TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    details_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS section_titles (
                    publication_id TEXT NOT NULL REFERENCES publications(id),
                    section_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    PRIMARY KEY (publication_id, section_id)
                );
                CREATE TABLE IF NOT EXISTS chapter_orders (
                    publication_id TEXT PRIMARY KEY REFERENCES publications(id),
                    chapter_ids_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS collection_sources (
                    publication_id TEXT NOT NULL REFERENCES publications(id),
                    section_id TEXT NOT NULL,
                    section_json TEXT,
                    source_path TEXT,
                    included INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (publication_id, section_id)
                );
                CREATE TABLE IF NOT EXISTS speech_spending (
                    batch_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    provider_id TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('reserved', 'submitted', 'completed')),
                    estimate_micros INTEGER NOT NULL,
                    actual_micros INTEGER,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (batch_id, request_id)
                );
                """
            )
            connection.execute("BEGIN IMMEDIATE")
            columns = {column["name"] for column in connection.execute("PRAGMA table_info(jobs)")}
            if "provider_id" not in columns:
                connection.execute("ALTER TABLE jobs ADD COLUMN provider_id TEXT")
            if "voice_name" not in columns:
                connection.execute("ALTER TABLE jobs ADD COLUMN voice_name TEXT")
            if "actual_cost_known" not in columns:
                connection.execute(
                    "ALTER TABLE jobs ADD COLUMN actual_cost_known INTEGER NOT NULL DEFAULT 1"
                )
            if "parent_job_id" not in columns:
                connection.execute(
                    "ALTER TABLE jobs ADD COLUMN parent_job_id TEXT REFERENCES jobs(id)"
                )
            connection.execute("CREATE INDEX IF NOT EXISTS jobs_parent ON jobs(parent_job_id)")
            publications = {
                column["name"] for column in connection.execute("PRAGMA table_info(publications)")
            }
            if "removed_at" not in publications:
                connection.execute("ALTER TABLE publications ADD COLUMN removed_at TEXT")

    def save_publication(self, publication: Publication, ir_path: Path) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO publications(id,title,authors_json,doi,ir_path,source_sha256,imported_at)
                VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    title=excluded.title,
                    authors_json=excluded.authors_json,
                    doi=excluded.doi,
                    ir_path=excluded.ir_path,
                    source_sha256=excluded.source_sha256,
                    imported_at=excluded.imported_at,
                    removed_at=NULL
                """,
                (
                    publication.id,
                    publication.metadata.title,
                    json.dumps(publication.metadata.authors),
                    publication.metadata.doi,
                    str(ir_path),
                    publication.source_sha256,
                    publication.imported_at.isoformat(),
                ),
            )
        self.add_activity(publication.id, "success", "Publication imported and indexed")

    def list_publications(self) -> list[dict]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM publications WHERE removed_at IS NULL ORDER BY imported_at DESC"
            ).fetchall()
        return [
            {
                **dict(row),
                "authors": json.loads(row["authors_json"]),
            }
            for row in rows
        ]

    def list_removed_publications(self) -> list[dict]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT id,title,removed_at FROM publications WHERE removed_at IS NOT NULL "
                "ORDER BY removed_at DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def remove_publication(self, publication_id: str) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            busy = connection.execute(
                """SELECT 1 FROM jobs WHERE publication_id = ?
                AND status IN ('queued', 'running') LIMIT 1""",
                (publication_id,),
            ).fetchone()
            if busy:
                raise ValueError("Wait for processing to finish before removing this book.")
            changed = connection.execute(
                "UPDATE publications SET removed_at = ? WHERE id = ? AND removed_at IS NULL",
                (_now(), publication_id),
            )
            if not changed.rowcount:
                raise KeyError(publication_id)

    def restore_publication(self, publication_id: str) -> None:
        with self.connect() as connection:
            changed = connection.execute(
                "UPDATE publications SET removed_at = NULL WHERE id = ?", (publication_id,)
            )
            if not changed.rowcount:
                raise KeyError(publication_id)

    def get_publication_record(self, publication_id: str, *, include_removed: bool = False) -> dict:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM publications WHERE id = ? AND (removed_at IS NULL OR ?)",
                (publication_id, include_removed),
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown publication: {publication_id}")
        return dict(row)

    def load_publication(
        self, publication_id: str, *, include_removed: bool = False
    ) -> Publication:
        record = self.get_publication_record(publication_id, include_removed=include_removed)
        return Publication.from_versioned_json(Path(record["ir_path"]).read_text(encoding="utf-8"))

    def section_titles(self, publication_id: str) -> dict[str, str]:
        with self.connect() as connection:
            return dict(
                connection.execute(
                    "SELECT section_id, title FROM section_titles WHERE publication_id = ?",
                    (publication_id,),
                ).fetchall()
            )

    def set_section_title(self, publication_id: str, section_id: str, title: str) -> None:
        with self.connect() as connection:
            result = connection.execute(
                """INSERT INTO section_titles (publication_id, section_id, title)
                   SELECT id, ?, ? FROM publications WHERE id = ? AND removed_at IS NULL
                   ON CONFLICT(publication_id, section_id) DO UPDATE SET title = excluded.title""",
                (section_id, title, publication_id),
            )
            if result.rowcount != 1:
                raise KeyError(publication_id)

    def collection_sources(self, publication_id: str) -> list[dict]:
        with self.connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM collection_sources WHERE publication_id = ? ORDER BY rowid",
                    (publication_id,),
                )
            ]

    def add_collection_sources(
        self, publication_id: str, sources: list[tuple[str, str, str]]
    ) -> None:
        with self.connect() as connection:
            connection.executemany(
                """INSERT INTO collection_sources
                   (publication_id, section_id, section_json, source_path) VALUES (?, ?, ?, ?)""",
                [(publication_id, *source) for source in sources],
            )

    def include_collection_source(
        self, publication_id: str, section_id: str, include: bool
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO collection_sources (publication_id, section_id, included)
                   VALUES (?, ?, ?) ON CONFLICT(publication_id, section_id)
                   DO UPDATE SET included = excluded.included""",
                (publication_id, section_id, int(include)),
            )

    def chapter_order(self, publication_id: str) -> tuple[str, ...]:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT chapter_ids_json FROM chapter_orders WHERE publication_id = ?",
                (publication_id,),
            ).fetchone()
        return tuple(json.loads(row["chapter_ids_json"])) if row else ()

    def move_chapter(
        self,
        publication_id: str,
        original_order: tuple[str, ...],
        chapter_id: str,
        neighbor_id: str,
        step: int,
    ) -> None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT chapter_orders.chapter_ids_json FROM publications
                   LEFT JOIN chapter_orders ON publication_id = publications.id
                   WHERE publications.id = ? AND removed_at IS NULL""",
                (publication_id,),
            ).fetchone()
            if row is None:
                raise KeyError(publication_id)
            saved = tuple(json.loads(row["chapter_ids_json"])) if row["chapter_ids_json"] else ()
            order = list(ordered_chapter_ids(original_order, saved))
            if chapter_id not in order or neighbor_id not in order:
                raise ValueError("Choose a chapter in this book.")
            current, neighbor = order.index(chapter_id), order.index(neighbor_id)
            if step not in (-1, 1) or neighbor != current + step:
                raise ValueError("The chapter order changed. Check the order and try again.")
            order[current], order[neighbor] = order[neighbor], order[current]
            connection.execute(
                """INSERT INTO chapter_orders (publication_id, chapter_ids_json) VALUES (?, ?)
                   ON CONFLICT(publication_id) DO UPDATE SET chapter_ids_json = excluded.chapter_ids_json""",
                (publication_id, json.dumps(order)),
            )

    def create_job(
        self,
        publication_id: str,
        section_id: str | None,
        stage: str,
        *,
        provider_id: str | None = None,
        voice_name: str | None = None,
        parent_job_id: str | None = None,
    ) -> str:
        job_id = f"job-{uuid.uuid4().hex[:12]}"
        now = _now()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            available = connection.execute(
                "SELECT 1 FROM publications WHERE id = ? AND removed_at IS NULL", (publication_id,)
            ).fetchone()
            if not available:
                raise ValueError("This publication is no longer in the Library.")
            if parent_job_id is not None:
                parent = connection.execute(
                    "SELECT 1 FROM jobs WHERE id = ? AND publication_id = ? "
                    "AND stage = 'book' AND status = 'running'",
                    (parent_job_id, publication_id),
                ).fetchone()
                if stage != "speech" or section_id is None or parent is None:
                    raise ValueError(
                        "A chapter job must belong to a running audiobook for this publication."
                    )
            if stage == "book":
                active = connection.execute(
                    """SELECT 1 FROM jobs WHERE publication_id = ? AND stage = 'book'
                    AND status IN ('queued', 'running') LIMIT 1""",
                    (publication_id,),
                ).fetchone()
                if active:
                    raise ValueError("An audiobook is already being generated for this book.")
            connection.execute(
                """INSERT INTO jobs(
                    id,publication_id,section_id,stage,status,progress,message,created_at,
                    updated_at,provider_id,voice_name,parent_job_id
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    job_id,
                    publication_id,
                    section_id,
                    stage,
                    "queued",
                    0,
                    "Queued",
                    now,
                    now,
                    provider_id,
                    voice_name,
                    parent_job_id,
                ),
            )
        return job_id

    def update_job(
        self,
        job_id: str,
        *,
        if_status: tuple[str, ...] = (),
        failure: dict | None = None,
        **changes: object,
    ) -> bool:
        allowed = {
            "status",
            "progress",
            "message",
            "estimated_cost_usd",
            "actual_cost_usd",
            "actual_cost_known",
            "output_path",
            "error",
            "paused",
        }
        invalid = set(changes) - allowed
        if invalid:
            raise ValueError(f"Invalid job fields: {', '.join(sorted(invalid))}")
        changes["updated_at"] = _now()
        columns = ", ".join(f"{key} = ?" for key in changes)
        condition = f" AND status IN ({','.join('?' for _ in if_status)})" if if_status else ""
        with self.connect() as connection:
            updated = connection.execute(
                f"""UPDATE jobs SET {columns} WHERE id = ?{condition}
                AND publication_id IN (SELECT id FROM publications WHERE removed_at IS NULL)""",  # noqa: S608 - allowlisted columns
                (*changes.values(), job_id, *if_status),
            )
            if updated.rowcount and failure is not None:
                connection.execute(
                    "INSERT OR REPLACE INTO diagnostics VALUES (?, ?, ?, ?)",
                    (job_id, changes["message"], changes["updated_at"], json.dumps(failure)),
                )
            return updated.rowcount == 1

    def fail_job(
        self,
        job_id: str,
        exc: Exception,
        operation: str,
        *,
        if_status: tuple[str, ...] = (),
        **context: str | int,
    ) -> None:
        self.update_job(
            job_id,
            if_status=if_status,
            status="failed",
            paused=0,
            error=str(exc),
            message=operation,
            failure={**failure_details(exc), **context},
        )

    def record_diagnostic(self, operation: str, exc: Exception) -> str:
        identifier = f"report-{uuid.uuid4().hex[:12]}"
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO diagnostics VALUES (?, ?, ?, ?)",
                (identifier, operation, _now(), json.dumps(failure_details(exc))),
            )
        return identifier

    def diagnostic(self, identifier: str) -> dict | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM diagnostics WHERE id = ?", (identifier,)
            ).fetchone()
        if row is None:
            return None
        return {
            "operation": row["operation"],
            "created_at": row["created_at"],
            "details": json.loads(row["details_json"]),
        }

    def recent_import_diagnostics(self) -> list[dict]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT id, operation, created_at FROM diagnostics WHERE id LIKE 'report-%' "
                "ORDER BY created_at DESC LIMIT 10"
            ).fetchall()
        return [dict(row) for row in rows]

    def list_unfinished_speech_jobs(self, provider_id: str) -> list[dict]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT * FROM jobs WHERE stage = 'speech' AND section_id IS NOT NULL
                AND provider_id = ? AND status IN ('queued', 'running')""",
                (provider_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_job(self, job_id: str) -> dict:
        with self.connect() as connection:
            row = connection.execute(
                """SELECT jobs.* FROM jobs JOIN publications ON publications.id = jobs.publication_id
                WHERE jobs.id = ? AND publications.removed_at IS NULL""",
                (job_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown job: {job_id}")
        job = dict(row)
        if not job["actual_cost_known"]:
            job["actual_cost_usd"] = None
        return job

    def list_jobs(self, limit: int = 30, *, include_related: bool = False) -> list[dict]:
        with self.connect() as connection:
            visible = """WITH visible AS (
                    SELECT jobs.* FROM jobs JOIN publications ON publications.id = jobs.publication_id
                    WHERE publications.removed_at IS NULL
                )"""
            if include_related:
                query = (
                    visible
                    + """, recent_roots AS (
                    SELECT id FROM visible WHERE parent_job_id IS NULL ORDER BY updated_at DESC LIMIT ?
                ), roots AS (
                    SELECT id FROM recent_roots
                    UNION
                    SELECT COALESCE(parent_job_id, id) FROM visible
                    WHERE status IN ('queued', 'running', 'paused')
                )
                SELECT * FROM visible WHERE COALESCE(parent_job_id, id) IN (SELECT id FROM roots)
                ORDER BY updated_at DESC"""
                )
            else:
                query = (
                    visible
                    + """
                SELECT * FROM visible WHERE status IN ('queued', 'running', 'paused')
                OR id IN (SELECT id FROM visible ORDER BY updated_at DESC LIMIT ?)
                ORDER BY updated_at DESC"""
                )
            rows = connection.execute(query, (limit,)).fetchall()
        jobs = [dict(row) for row in rows]
        for job in jobs:
            if not job["actual_cost_known"]:
                job["actual_cost_usd"] = None
        return jobs

    def list_completed_speech_jobs(self, publication_id: str, section_id: str) -> list[dict]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT id, provider_id, voice_name, output_path FROM jobs
                WHERE publication_id = ? AND section_id = ?
                  AND stage = 'speech' AND status = 'completed' AND output_path IS NOT NULL
                ORDER BY updated_at DESC""",
                (publication_id, section_id),
            ).fetchall()
        by_path = {}
        for row in rows:
            by_path.setdefault(row["output_path"], dict(row))
        return list(by_path.values())

    def add_activity(self, publication_id: str | None, level: str, message: str) -> None:
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO activity(publication_id,level,message,created_at) VALUES(?,?,?,?)",
                (publication_id, level, message, _now()),
            )

    def list_activity(self, limit: int = 40) -> list[dict]:
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT activity.* FROM activity
                LEFT JOIN publications ON publications.id = activity.publication_id
                WHERE publications.removed_at IS NULL ORDER BY activity.id DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]
