"""Student outcomes are independent of editable and archived grade reports."""
SCHOOL_OUTCOMES_SQL = """
IF OBJECT_ID(N'dbo.school_outcome_events', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.school_outcome_events (
        participant_id INT NOT NULL REFERENCES dbo.participants(participant_id),
        school_year INT NOT NULL,
        revision INT NOT NULL,
        residential_id INT NOT NULL REFERENCES dbo.residentials(residential_id),
        grade_level VARCHAR(20) NOT NULL,
        outcome VARCHAR(12) NOT NULL,
        user_id INT NOT NULL,
        username NVARCHAR(100) NOT NULL,
        confirmed_at DATETIME2 NOT NULL,
        CONSTRAINT PK_school_outcome_events PRIMARY KEY(participant_id, school_year, revision),
        CONSTRAINT CK_school_outcome_events_outcome
            CHECK (outcome IN ('promoted','retained','graduated','pending'))
    );
    CREATE INDEX IX_school_outcome_events_period
        ON dbo.school_outcome_events(school_year, residential_id);
END;
"""
