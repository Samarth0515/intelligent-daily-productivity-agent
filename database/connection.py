import sqlite3

from contextlib import contextmanager
from config import DATABASE_PATH

@contextmanager
def get_connection():

    connection = sqlite3.connect(
        DATABASE_PATH,
        timeout=10  
    )

    connection.row_factory = sqlite3.Row

    try:
        yield connection
        connection.commit()

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()



import sqlite3

from contextlib import contextmanager
from config import DATABASE_PATH


@contextmanager
def get_connection():

    connection = sqlite3.connect(
        DATABASE_PATH,
        timeout=10
    )

    connection.row_factory = sqlite3.Row

    try:
        yield connection
        connection.commit()

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()


def initialize_database():

    with get_connection() as connection:

        connection.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,

                name TEXT NOT NULL
                    CHECK(length(trim(name)) > 0),

                duration_minutes INTEGER NOT NULL
                    CHECK(duration_minutes > 0
                    AND duration_minutes <= 1440),

                task_date TEXT NOT NULL,

                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN (
                        'pending',
                        'in_progress',
                        'awaiting_feedback',
                        'completed',
                        'partially_completed',
                        'incomplete'
                    )),

                feedback TEXT,

                created_at TEXT NOT NULL,

                updated_at TEXT NOT NULL
            )
        """)
        

        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_tasks_date
            ON tasks(task_date)
        """)


        
        connection.execute("""
            CREATE TABLE IF NOT EXISTS schedules (
                id TEXT PRIMARY KEY,

                schedule_date TEXT NOT NULL UNIQUE,

                status TEXT NOT NULL
                    CHECK(status IN (
                        'draft',
                        'confirmed',
                        'ended'
                    )),

                schedule_json TEXT NOT NULL
            )
        """)


        for operation, reference in [
            ("INSERT", "NEW"),
            ("UPDATE", "OLD"),
            ("DELETE", "OLD")
        ]:

            connection.execute(f"""
                CREATE TRIGGER IF NOT EXISTS
                    lock_tasks_{operation.lower()}

                BEFORE {operation} ON tasks

                WHEN EXISTS (
                    SELECT 1 FROM schedules
                    WHERE schedule_date = {reference}.task_date
                    AND status IN ('confirmed', 'ended')
                )

                BEGIN
                    SELECT RAISE(
                        ABORT,
                        'Schedule is locked for this day.'
                    );
                END
            """)

        
        for operation, reference in [
            ("INSERT", "NEW"),
            ("UPDATE", "OLD"),
            ("DELETE", "OLD")
        ]:

            connection.execute(f"""
                CREATE TRIGGER IF NOT EXISTS
                    invalidate_draft_{operation.lower()}

                AFTER {operation} ON tasks

                BEGIN
                    DELETE FROM schedules
                    WHERE schedule_date = {reference}.task_date
                    AND status = 'draft';
                END
            """)

