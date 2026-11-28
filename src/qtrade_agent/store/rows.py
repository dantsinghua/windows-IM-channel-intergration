"""Row projections shared by SQLite repositories."""


def first_row(cursor):
    row = cursor.fetchone()
    return dict(row) if row else None


def all_rows(cursor):
    return [dict(row) for row in cursor.fetchall()]


def insert_record(connection, table, values):
    """Insert a projection of persisted columns using bound values."""
    columns = ",".join(values)
    placeholders = ",".join("?" for _ in values)
    return connection.execute(f"INSERT INTO {table}({columns}) VALUES ({placeholders})", tuple(values.values()))
