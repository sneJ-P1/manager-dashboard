"""Bulk persist the independently keyed MTP control register."""
from psycopg2.extras import execute_values


COLUMNS = (
    "task_id", "object_id", "action", "owner", "due_on", "state",
    "task_kind", "mail_id", "started_on", "closed_on", "note",
)
SQL_COLUMNS = ", ".join(COLUMNS)
SQL_UPDATES = ", ".join(f"{key} = EXCLUDED.{key}" for key in COLUMNS[1:])
BEFORE = ", ".join(f"task_current.{key}" for key in COLUMNS[1:])
AFTER = ", ".join(f"EXCLUDED.{key}" for key in COLUMNS[1:])


def apply_tasks(cursor, rows, removed_ids):
    if removed_ids:
        cursor.execute("DELETE FROM task_current WHERE task_id = ANY(%s)", (removed_ids,))
    if rows:
        execute_values(
            cursor,
            f"""INSERT INTO task_current ({SQL_COLUMNS}) VALUES %s
                ON CONFLICT (task_id) DO UPDATE SET {SQL_UPDATES}
                WHERE ROW({BEFORE}) IS DISTINCT FROM ROW({AFTER})""",
            [tuple(row[key] for key in COLUMNS) for row in rows],
        )
