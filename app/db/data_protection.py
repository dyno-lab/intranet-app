"""Read-only SQL Server encryption checks. Missing metadata is never a pass."""
from sqlalchemy.exc import SQLAlchemyError


CONNECTION_SQL = """SELECT encrypt_option FROM sys.dm_exec_connections
WHERE session_id = @@SPID AND parent_connection_id IS NULL"""
TDE_SQL = """SELECT CASE WHEN k.encryption_state IS NULL AND d.is_encrypted = 0
                          THEN 0 ELSE k.encryption_state END
FROM sys.databases AS d
LEFT JOIN sys.dm_database_encryption_keys AS k ON k.database_id = d.database_id
WHERE d.database_id = DB_ID()"""
BACKUP_SQL = """SELECT TOP (1) key_algorithm FROM msdb.dbo.backupset
WHERE database_name = DB_NAME() AND type = 'D' AND backup_finish_date IS NOT NULL
ORDER BY backup_finish_date DESC, backup_set_id DESC"""


def _read(connection, sql):
    try:
        return connection.exec_driver_sql(sql).scalar()
    except SQLAlchemyError:
        # Diagnostics must work with the application's ordinary permissions.
        return None


def tde_enabled(connection) -> bool | None:
    state = _read(connection, TDE_SQL)
    return None if state is None else state == 3


def encryption_status(connection) -> dict[str, bool | None]:
    transport = _read(connection, CONNECTION_SQL)
    database = tde_enabled(connection)
    algorithm = _read(connection, BACKUP_SQL)
    return {
        "connection": {"TRUE": True, "FALSE": False}.get(str(transport).upper()),
        "database": database,
        "backup": None if not algorithm else algorithm.upper() != "NO_ENCRYPTION",
    }
