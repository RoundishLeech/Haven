"""Durable, fail-closed creation journal for a single operator inventory."""

import json
import sqlite3
from pathlib import Path


class InventoryError(Exception):
    pass


class Inventory:
    def __init__(self, path, create=False):
        path = Path(path)
        if not create and not path.is_file():
            raise InventoryError("inventory does not exist")
        self.db = sqlite3.connect(str(path), timeout=10)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA journal_mode=DELETE")
        if create:
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS deployments (
                    project_id INTEGER NOT NULL,
                    hostname TEXT NOT NULL,
                    request TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    server_id INTEGER,
                    disk_ids TEXT,
                    PRIMARY KEY (project_id, hostname)
                )
            """)
            self.db.commit()

    def close(self):
        self.db.close()

    def reserve(self, request):
        encoded = json.dumps(request, sort_keys=True, separators=(",", ":"))
        try:
            with self.db:
                self.db.execute(
                    "INSERT INTO deployments VALUES (?, ?, ?, 'create_pending', NULL, NULL)",
                    (request["project_id"], request["hostname"], encoded),
                )
        except sqlite3.IntegrityError:
            raise InventoryError(
                "deployment already recorded; do not retry creation; inspect inventory and reconcile"
            ) from None

    def get(self, request):
        row = self.db.execute(
            "SELECT request, phase, server_id, disk_ids FROM deployments "
            "WHERE project_id = ? AND hostname = ?",
            (request["project_id"], request["hostname"]),
        ).fetchone()
        if row is None:
            raise InventoryError("deployment is not recorded in this inventory")
        encoded = json.dumps(request, sort_keys=True, separators=(",", ":"))
        if row[0] != encoded:
            raise InventoryError("request differs from the recorded deployment")
        return {"phase": row[1], "server_id": row[2],
                "disk_ids": json.loads(row[3]) if row[3] else None}

    def record_server(self, request, server_id):
        with self.db:
            result = self.db.execute(
                "UPDATE deployments SET phase = 'server_recorded', server_id = ? "
                "WHERE project_id = ? AND hostname = ? AND phase = 'create_pending'",
                (server_id, request["project_id"], request["hostname"]),
            )
            if result.rowcount != 1:
                raise InventoryError("creation intent is not pending")

    def record_disks(self, request, disk_ids):
        encoded = json.dumps(disk_ids, sort_keys=True)
        with self.db:
            result = self.db.execute(
                "UPDATE deployments SET disk_ids = ? "
                "WHERE project_id = ? AND hostname = ? AND phase = 'server_recorded' "
                "AND (disk_ids IS NULL OR disk_ids = ?)",
                (encoded, request["project_id"], request["hostname"], encoded),
            )
            if result.rowcount != 1:
                raise InventoryError("server or disk identities changed; inspect manually")
