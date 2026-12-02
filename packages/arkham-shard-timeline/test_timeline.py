"""Quick verification test for Timeline Shard functionality."""

from datetime import datetime

from arkham_shard_timeline.extraction import DateExtractor
from arkham_shard_timeline.merging import TimelineMerger
from arkham_shard_timeline.conflicts import ConflictDetector
from arkham_shard_timeline.models import (
    ExtractionContext,
    MergeStrategy,
    ConflictType,
)


def test_date_extraction():
    """Test date extraction with various formats."""

    extractor = DateExtractor()

    test_texts = [
        "The meeting occurred on January 15, 2024.",
        "The contract was signed 3 days ago.",
        "The project started in Q3 2023.",
        "Around 2020, the company was founded.",
        "Last Tuesday we had a discussion.",
        "The deadline is 2024-12-31.",
        "In mid-2024, we will launch.",
        "The 1990s were significant.",
    ]

    context = ExtractionContext(reference_date=datetime(2024, 12, 15))

    expected = [
        "2024-01-15", "2024-12-12", "2023-07-01", "2020-06-30",
        "2024-12-10", "2024-12-31", "2024-06-30", "1990-01-01",
    ]
    for text, date in zip(test_texts, expected, strict=True):
        events = extractor.extract_events(text, "test-doc", context)
        assert [e.date_start.date().isoformat() for e in events] == [date]


def test_date_normalization():
    """Test date normalization."""

    extractor = DateExtractor()

    dates_to_normalize = [
        "January 15, 2024",
        "15/01/2024",
        "2024-01-15",
        "mid-2024",
        "Q3 2024",
        "yesterday",
        "around 2020",
    ]

    context = ExtractionContext(reference_date=datetime(2024, 12, 15))

    expected = [
        "2024-01-15", "2024-01-15", "2024-01-15", "2024-06-30",
        "2024-07-01", "2024-12-14", "2020-06-30",
    ]
    for date_str, date in zip(dates_to_normalize, expected, strict=True):
        normalized = extractor.normalize_date(date_str, context)
        assert normalized.normalized.date().isoformat() == date


def test_timeline_merging():
    """Test timeline merging."""

    from arkham_shard_timeline.models import TimelineEvent, EventType, DatePrecision
    import uuid

    # Create some test events
    events = [
        TimelineEvent(
            id=str(uuid.uuid4()),
            document_id="doc1",
            text="Meeting on Jan 15",
            date_start=datetime(2024, 1, 15),
            precision=DatePrecision.DAY,
            confidence=0.95,
            event_type=EventType.OCCURRENCE,
        ),
        TimelineEvent(
            id=str(uuid.uuid4()),
            document_id="doc2",
            text="Meeting on Jan 15",
            date_start=datetime(2024, 1, 15),
            precision=DatePrecision.DAY,
            confidence=0.90,
            event_type=EventType.OCCURRENCE,
        ),
        TimelineEvent(
            id=str(uuid.uuid4()),
            document_id="doc1",
            text="Follow-up on Jan 20",
            date_start=datetime(2024, 1, 20),
            precision=DatePrecision.DAY,
            confidence=0.85,
            event_type=EventType.OCCURRENCE,
        ),
    ]

    merger = TimelineMerger()

    # Test chronological merge
    result = merger.merge(events, strategy=MergeStrategy.CHRONOLOGICAL)

    assert result.count == 3

    # Test deduplicated merge
    result = merger.merge(events, strategy=MergeStrategy.DEDUPLICATED)

    assert (result.count, result.duplicates_removed) == (2, 1)


def test_conflict_detection():
    """Test conflict detection."""

    from arkham_shard_timeline.models import TimelineEvent, EventType, DatePrecision
    import uuid

    # Create events with conflicts
    events = [
        TimelineEvent(
            id=str(uuid.uuid4()),
            document_id="doc1",
            text="Meeting on Jan 15",
            date_start=datetime(2024, 1, 15),
            precision=DatePrecision.DAY,
            confidence=0.95,
            event_type=EventType.OCCURRENCE,
            entities=["person1"],
        ),
        TimelineEvent(
            id=str(uuid.uuid4()),
            document_id="doc2",
            text="Meeting on Jan 17",
            date_start=datetime(2024, 1, 17),
            precision=DatePrecision.DAY,
            confidence=0.90,
            event_type=EventType.OCCURRENCE,
            entities=["person1"],
        ),
    ]

    detector = ConflictDetector(tolerance_days=0)

    conflicts = detector.detect_conflicts(events, conflict_types=[ConflictType.CONTRADICTION])

    assert len(conflicts) == 1
    assert conflicts[0].type == ConflictType.CONTRADICTION
