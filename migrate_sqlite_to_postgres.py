"""One-time import of a local SkillGraph SQLite database into configured PostgreSQL.

Usage: set DATABASE_URL, then run `python migrate_sqlite_to_postgres.py [path-to-skillgraph.db]`.
Uploads stay in the project's uploads folder; copy that folder with the project.
"""
import sqlite3
import sys
from pathlib import Path

import app

TABLES = ("users", "profiles", "education", "skills", "projects", "documents",
          "internships", "progress", "goals", "feedback", "notifications", "activity", "email_tokens", "analysis_history")

def main():
    if not app.DATABASE_URL:
        raise SystemExit("DATABASE_URL is not configured. Set it in .env before migrating.")
    source=Path(sys.argv[1]).resolve() if len(sys.argv)>1 else app.BASE/"skillgraph.db"
    if not source.is_file(): raise SystemExit(f"SQLite source database not found: {source}")
    old=sqlite3.connect(source); old.row_factory=sqlite3.Row
    new=app.db()
    try:
        available={row["name"] for row in old.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in TABLES:
            if new.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]:
                raise SystemExit(f"PostgreSQL table {table} is not empty; refusing to risk duplicate/imported data.")
        for table in TABLES:
            if table not in available: continue
            rows=old.execute(f"SELECT * FROM {table}").fetchall()
            if not rows: continue
            columns=list(rows[0].keys())
            names=", ".join(columns)
            marks=", ".join("?" for _ in columns)
            for row in rows:
                new.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})",tuple(row[col] for col in columns))
            if "id" in columns:
                new.execute(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), COALESCE(MAX(id), 1), MAX(id) IS NOT NULL) FROM {table}")
            print(f"Imported {len(rows)} rows from {table}")
        new.commit()
        print("Migration completed. Copy the project's uploads folder alongside the app.")
    finally:
        old.close(); new.close()

if __name__=="__main__": main()
