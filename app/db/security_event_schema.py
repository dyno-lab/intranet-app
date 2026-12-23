SECURITY_EVENTS_SQL = """
IF OBJECT_ID(N'dbo.platform_security_events', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.platform_security_events (
        event_id INT IDENTITY(1,1) NOT NULL PRIMARY KEY,
        bucket DATETIME2(6) NOT NULL,
        occurred_at DATETIME2(6) NOT NULL,
        user_id INT NULL,
        category VARCHAR(12) NOT NULL,
        reason VARCHAR(32) NOT NULL,
        area VARCHAR(32) NOT NULL,
        status_code INT NOT NULL,
        [count] INT NOT NULL CONSTRAINT DF_platform_security_events_count DEFAULT 1
    );
END;

IF NOT EXISTS (
    SELECT 1 FROM sys.indexes
    WHERE object_id = OBJECT_ID(N'dbo.platform_security_events')
      AND name = N'UX_platform_security_events_bucket'
)
BEGIN
    CREATE UNIQUE INDEX UX_platform_security_events_bucket
        ON dbo.platform_security_events(bucket, category, reason, area, status_code, user_id);
END;
"""
