"""Device-reported intervals for inspection and push delivery only.

The browser never reads these records. A normal end is known even if the
device stays closed. A later report can shorten an interval, never extend it.
"""
from contextlib import closing
import os
from pathlib import Path
import sqlite3

from .store import CoordinationError


class DevicePauses:
    def __init__(self, database_path):
        self.path = Path(str(database_path) + ".device-pauses.sqlite3")

    def record(self, device, report, now):
        start, until, end = (report.get(field) for field in ("started_ms", "until_ms", "ended_ms"))
        if (set(report) != {"started_ms", "until_ms", "ended_ms"}
                or any(type(value) is not int for value in (start, until, end))
                or not 0 < start <= end <= until or start > now * 1000 + 60000
                or until - start not in (minutes * 60000 for minutes in (15, 30, 60, 120, 480))):
            raise CoordinationError("Invalid device pause record.")
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS intervals (
                device TEXT NOT NULL, started_ms INTEGER NOT NULL, until_ms INTEGER NOT NULL,
                ended_ms INTEGER NOT NULL, PRIMARY KEY (device, started_ms))""")
            db.execute("""INSERT INTO intervals VALUES (?, ?, ?, ?)
                ON CONFLICT(device, started_ms) DO UPDATE SET ended_ms=min(ended_ms, excluded.ended_ms)""",
                       (device, start, until, end))
            db.execute("""DELETE FROM intervals WHERE device=? AND started_ms IN
                (SELECT started_ms FROM intervals WHERE device=? ORDER BY started_ms DESC LIMIT -1 OFFSET 100)""",
                       (device, device))

    def quiet(self, device, now):
        if not self.path.exists():
            return False
        try:
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
                row = db.execute("""SELECT started_ms, ended_ms FROM intervals WHERE device=?
                                    ORDER BY started_ms DESC LIMIT 1""", (device,)).fetchone()
                return bool(row and row[0] <= now * 1000 < row[1] <= row[0] + 480 * 60000)
        except (sqlite3.Error, TypeError):
            # Missing or damaged history must not suppress notifications.
            return False
