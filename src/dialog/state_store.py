import json
import sqlite3
from pathlib import Path
from typing import Any


class StateStore:
    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._db_path)

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_state (
                    user_id INTEGER PRIMARY KEY,
                    state_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS extra_allowed_user_id (
                    user_id INTEGER PRIMARY KEY NOT NULL
                )
                """
            )
            conn.commit()

    def list_extra_allowed_user_ids(self) -> list[int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT user_id FROM extra_allowed_user_id ORDER BY user_id").fetchall()
        return [int(r[0]) for r in rows]

    def add_extra_allowed_user_id(self, user_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO extra_allowed_user_id(user_id) VALUES (?)",
                (user_id,),
            )
            conn.commit()

    def get(self, user_id: int) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT state_json FROM user_state WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return {}
        return json.loads(row[0])

    def _sanitize_for_storage(self, value: Any) -> Any:
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        if isinstance(value, list):
            out: list[Any] = []
            for item in value:
                cleaned = self._sanitize_for_storage(item)
                if cleaned is not None or item is None:
                    out.append(cleaned)
            return out
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for key, item in value.items():
                if str(key).startswith("_"):
                    # Runtime-only fields (e.g. bound clients) must not persist.
                    continue
                cleaned = self._sanitize_for_storage(item)
                if cleaned is not None or item is None:
                    out[str(key)] = cleaned
            return out
        # Drop non-JSON runtime objects.
        return None

    def set(self, user_id: int, state: dict[str, Any]) -> None:
        payload = json.dumps(self._sanitize_for_storage(state), ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO user_state(user_id, state_json) VALUES(?, ?)
                ON CONFLICT(user_id) DO UPDATE SET state_json=excluded.state_json
                """,
                (user_id, payload),
            )
            conn.commit()
