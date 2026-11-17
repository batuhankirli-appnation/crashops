from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from .util import STATE_DIR, CrashopsError

SCHEMA = """
CREATE TABLE IF NOT EXISTS triaged (
    project      TEXT NOT NULL,
    issue_id     TEXT NOT NULL,
    version      TEXT NOT NULL DEFAULT '',
    bucket       TEXT NOT NULL,
    outcome      TEXT NOT NULL DEFAULT '',
    run_date     TEXT NOT NULL,
    pr_url       TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (project, issue_id, version)
);
CREATE TABLE IF NOT EXISTS dismissed (
    project      TEXT NOT NULL,
    issue_id     TEXT NOT NULL,
    version      TEXT NOT NULL,
    dismissal    TEXT NOT NULL,
    run_date     TEXT NOT NULL,
    PRIMARY KEY (project, issue_id, version)
);
CREATE TABLE IF NOT EXISTS runs (
    project    TEXT NOT NULL,
    run_date   TEXT NOT NULL,
    branch     TEXT NOT NULL DEFAULT '',
    pr_url     TEXT NOT NULL DEFAULT '',
    summary    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (project, run_date)
);
"""


def database_path() -> Path:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    return STATE_DIR / "state.db"


def connect(path: Path | None = None) -> sqlite3.Connection:
    try:
        connection = sqlite3.connect(path or database_path(), timeout=30)
        connection.executescript(SCHEMA)
    except sqlite3.Error as error:
        raise CrashopsError(f"could not open the crashops state database: {error}") from error
    return connection


def seen_keys(connection: sqlite3.Connection, project_id: str) -> set[tuple[str, str]]:
    with closing(connection.cursor()) as cursor:
        cursor.execute(
            "SELECT issue_id, version FROM triaged WHERE project = ? AND bucket != 'noise'",
            (project_id,),
        )
        return {(row[0], row[1]) for row in cursor.fetchall()}


def record_issue(
    connection: sqlite3.Connection,
    project_id: str,
    issue_id: str,
    version: str,
    bucket: str,
    outcome: str,
    run_date: str,
    pr_url: str,
) -> None:
    connection.execute(
        "INSERT INTO triaged (project, issue_id, version, bucket, outcome, run_date, pr_url) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(project, issue_id, version) DO UPDATE SET "
        "bucket = excluded.bucket, outcome = excluded.outcome, "
        "run_date = excluded.run_date, pr_url = excluded.pr_url",
        (project_id, issue_id, version, bucket, outcome, run_date, pr_url),
    )
    connection.commit()


def dismissed_keys(connection: sqlite3.Connection, project_id: str) -> dict[tuple[str, str], str]:
    with closing(connection.cursor()) as cursor:
        cursor.execute(
            "SELECT issue_id, version, dismissal FROM dismissed WHERE project = ?",
            (project_id,),
        )
        return {(row[0], row[1]): row[2] for row in cursor.fetchall()}


def record_dismissal(
    connection: sqlite3.Connection,
    project_id: str,
    issue_id: str,
    version: str,
    dismissal: str,
    run_date: str,
) -> None:
    connection.execute(
        "INSERT INTO dismissed (project, issue_id, version, dismissal, run_date) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(project, issue_id, version) DO UPDATE SET "
        "dismissal = excluded.dismissal, run_date = excluded.run_date",
        (project_id, issue_id, version, dismissal, run_date),
    )
    connection.commit()


def record_run(
    connection: sqlite3.Connection,
    project_id: str,
    run_date: str,
    branch: str,
    pr_url: str,
    summary: str,
) -> None:
    connection.execute(
        "INSERT INTO runs (project, run_date, branch, pr_url, summary) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(project, run_date) DO UPDATE SET "
        "branch = excluded.branch, pr_url = excluded.pr_url, summary = excluded.summary",
        (project_id, run_date, branch, pr_url, summary),
    )
    connection.commit()


def forget(connection: sqlite3.Connection, project_id: str) -> int:
    cursor = connection.execute("DELETE FROM triaged WHERE project = ?", (project_id,))
    removed = cursor.rowcount
    cursor = connection.execute("DELETE FROM dismissed WHERE project = ?", (project_id,))
    connection.commit()
    return removed + cursor.rowcount
