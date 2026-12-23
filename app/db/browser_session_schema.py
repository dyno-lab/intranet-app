BROWSER_SESSIONS_SQL = """
IF OBJECT_ID(N'dbo.platform_browser_sessions', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.platform_browser_sessions (
        token_digest VARCHAR(64) NOT NULL PRIMARY KEY,
        user_id INT NOT NULL,
        expires_at BIGINT NOT NULL,
        absolute_end BIGINT NOT NULL
    );
    CREATE INDEX IX_browser_sessions_expires ON dbo.platform_browser_sessions(expires_at);
END;
"""
