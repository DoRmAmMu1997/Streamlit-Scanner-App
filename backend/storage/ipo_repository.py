"""SQLAlchemy operations for IPO persistence.

Beginner note:
    Every function receives a caller-owned ``Session`` and may flush, but does
    not commit or open another transaction. The domain repository can therefore
    combine parent checks, child inserts, and compare-and-set transitions into
    one atomic unit of work.

All SQL construction stays in ``backend.storage`` so the IPO domain façade can
remain framework-independent and the repository-boundary CI guard stays true.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Mapping
from typing import Any, cast

from sqlalchemy import func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from backend.storage.models import (
    IpoDocument,
    IpoEnrichmentSignal,
    IpoExtractionProposal,
    IpoFinancial,
    IpoIssue,
    IpoManualExtraction,
    IpoManualFinancialPeriod,
    IpoManualPeerValuation,
    IpoRecommendation,
    IpoScore,
    IpoScoringState,
    IpoSubscription,
)


def lock_ipo_scoring_state(
    session: Session, issue_id: int, *, expected_revision: int | None = None
) -> bool:
    """Acquire the shared issue serialization boundary in the caller transaction.

    Args:
        session: Caller-owned write transaction; do not commit inside this helper.
        issue_id: Issue whose state must be locked before subordinate input rows.
        expected_revision: Optional publication CAS token captured with evidence.

    Returns:
        Whether the state exists and the optional revision still matches.

    Beginner note:
        A no-op UPDATE takes a database write lock until commit. All scoring
        writers and downstream manual-baseline checks acquire this row first,
        avoiding inverted lock order. It also starts SQLite's real transaction
        before any nested savepoint. No manual-baseline authority is inferred
        from this broad scoring-input revision.
    """
    stmt = update(IpoScoringState).where(IpoScoringState.issue_id == issue_id)
    if expected_revision is not None:
        stmt = stmt.where(IpoScoringState.input_revision == expected_revision)
    result = cast(CursorResult[Any], session.execute(
        stmt.values(input_revision=IpoScoringState.input_revision)
        .execution_options(synchronize_session=False)
    ))
    return result.rowcount == 1


def advance_ipo_scoring_input_revision(session: Session, issue_id: int) -> None:
    """Atomically invalidate verification before changing any scoring input.

    Args:
        session: Caller-owned transaction retaining the lock through commit.
        issue_id: Parent issue initialized with a state row on creation.

    Raises:
        ValueError: If the issue lacks its required state row.

    Beginner note:
        SQL addition avoids lost updates. Input and revision changes roll back
        together. Multiple increments are safe: this is a monotonic mutation
        token, not an edit count, and deliberately stays outside fingerprints.
    """
    result = cast(CursorResult[Any], session.execute(
        update(IpoScoringState).where(IpoScoringState.issue_id == issue_id)
        .values(input_revision=IpoScoringState.input_revision + 1)
        .execution_options(synchronize_session=False)
    ))
    if result.rowcount != 1 and get_ipo_issue(session, issue_id) is not None:
        raise ValueError("IPO issue is missing its scoring state.")


def get_ipo_manual_revision(session: Session, issue_id: int) -> int | None:
    """Read the fresh manual-only generation in the caller's transaction.

    Args:
        session: Caller-owned scope, locked first when used for authority.
        issue_id: Parent issue identifier.

    Returns:
        Generation, or None for a missing state (never interpreted as zero).

    Beginner note:
        Select a scalar so an ORM identity cached before a concurrent commit
        cannot hide a newer manual correction. Backdated writes count too.
    """
    return session.scalar(select(IpoScoringState.manual_revision).where(IpoScoringState.issue_id == issue_id))


def get_ipo_scoring_state_values(
    session: Session, issue_id: int
) -> tuple[int, int | None, int | None, dt.datetime | None] | None:
    """Read fresh scalar state without consulting cached ORM identity objects.

    Args:
        session: Caller-owned read scope.
        issue_id: Issue to inspect.

    Returns:
        Revision, selected score, evaluated revision and UTC verification time,
        or None when no state exists.

    Beginner note:
        Repeating this SQL SELECT detects committed mutations between component
        reads under READ COMMITTED; session.get could reuse an obsolete object.
    """
    row = session.execute(select(
        IpoScoringState.input_revision, IpoScoringState.current_score_id,
        IpoScoringState.evaluated_revision, IpoScoringState.last_verified_at,
    ).where(IpoScoringState.issue_id == issue_id)).one_or_none()
    if row is None:
        return None
    verified = row[3]
    if verified is not None and verified.tzinfo is None:
        verified = verified.replace(tzinfo=dt.UTC)
    return row[0], row[1], row[2], verified


def list_ipo_scoring_state_values(
    session: Session,
) -> dict[int, tuple[int, int | None, int | None, dt.datetime | None]]:
    """Read every issue's scalar scoring state in one query.

    Args:
        session: Caller-owned read scope.

    Returns:
        Mapping of issue ID to the same tuple ``get_ipo_scoring_state_values``
        returns: revision, selected score, evaluated revision, verification time.

    Beginner note:
        Dashboard renders compare this cheap tuple with a cached evidence
        snapshot. Every scoring-input writer advances the revision, so an equal
        tuple proves the cached evidence is still the committed evidence.
    """
    rows = session.execute(select(
        IpoScoringState.issue_id, IpoScoringState.input_revision, IpoScoringState.current_score_id,
        IpoScoringState.evaluated_revision, IpoScoringState.last_verified_at,
    )).all()
    states: dict[int, tuple[int, int | None, int | None, dt.datetime | None]] = {}
    for issue_id, revision, score_id, evaluated, verified in rows:
        if verified is not None and verified.tzinfo is None:
            verified = verified.replace(tzinfo=dt.UTC)
        states[issue_id] = (revision, score_id, evaluated, verified)
    return states


def select_ipo_current_evaluation(
    session: Session, issue_id: int, score_id: int, *, input_revision: int, verified_at: dt.datetime
) -> None:
    """Publish a complete owned pair under the already-held state lock.

    Args:
        session: Caller transaction holding lock_ipo_scoring_state.
        issue_id: Owner of both the state and immutable score pair.
        score_id: Historical score to select, including a reused older receipt.
        input_revision: Evidence token verified by the caller's guarded calculation.
        verified_at: Actual aware UTC wall time of successful verification.

    Raises:
        ValueError: If the selected pair is incomplete, foreign, or revision changed.

    Beginner note:
        The single-column FK cannot enforce ownership. Check both issue and score
        here and on reads; no historical payload or calculation time is updated.
    """
    if get_ipo_evaluation_rows(session, issue_id, score_id) is None:
        raise ValueError("Current IPO evaluation must be complete and issue-owned.")
    result = cast(CursorResult[Any], session.execute(
        update(IpoScoringState).where(
            IpoScoringState.issue_id == issue_id,
            IpoScoringState.input_revision == input_revision,
        ).values(current_score_id=score_id, evaluated_revision=input_revision, last_verified_at=verified_at)
        .execution_options(synchronize_session=False)
    ))
    if result.rowcount != 1:
        raise ValueError("IPO scoring revision changed before selection.")


def insert_ipo_issue(session: Session, values: dict[str, Any]) -> IpoIssue:
    """Stage one issue and initialize its scoring state atomically.

    Args:
        session: Caller-owned transaction, committed by the domain facade.
        values: Validated issue columns.

    Returns:
        The flushed issue with a generated identifier and revision-zero state.

    Beginner note:
        State must exist from the same commit as the issue so every later input
        writer has a shared serialization row. An issue without evidence has no
        current score or verification timestamp."""
    row = IpoIssue(**values)
    session.add(row)
    session.flush()
    session.add(IpoScoringState(issue_id=row.id, input_revision=0))
    session.flush()
    return row


def get_ipo_issue(session: Session, issue_id: int) -> IpoIssue | None:
    """Load one issue by primary key without committing the caller's session."""
    return session.get(IpoIssue, issue_id)


def get_ipo_issue_by_sebi_key(session: Session, company_key: str) -> IpoIssue | None:
    """Return the single issue claimed by one normalized SEBI company key."""
    return session.scalar(select(IpoIssue).where(IpoIssue.sebi_company_key == company_key))


def list_unclaimed_ipo_issues_by_company_name(
    session: Session, company_name: str
) -> list[IpoIssue]:
    """Find legacy rows eligible for one conservative, case-insensitive claim."""
    stmt = select(IpoIssue).where(
        IpoIssue.sebi_company_key.is_(None),
        func.lower(IpoIssue.company_name) == company_name.casefold(),
    )
    return list(session.scalars(stmt))


def list_ipo_issue_rows(session: Session) -> list[IpoIssue]:
    """Return issues in the stable newest-date/company/id presentation order."""
    stmt = select(IpoIssue).order_by(
        IpoIssue.open_date.is_(None),
        IpoIssue.open_date.desc(),
        IpoIssue.company_name.asc(),
        IpoIssue.id.asc(),
    )
    return list(session.scalars(stmt))


def update_ipo_issue_row(
    session: Session, issue_id: int, values: dict[str, Any]
) -> IpoIssue | None:
    """Update an issue after atomically invalidating its scoring revision.

    Args:
        session: Caller transaction retaining the state lock until commit.
        issue_id: Parent issue to update.
        values: Validated replacement columns.

    Returns:
        The flushed issue, or None for a missing issue.

    Beginner note:
        Ingestion calls this storage helper directly, so a facade-only hook would
        miss scoring changes. Conservative invalidation is safe even when supplied
        values are unchanged; rollback restores both evidence and revision."""
    advance_ipo_scoring_input_revision(session, issue_id)
    row = session.get(IpoIssue, issue_id)
    if row is None:
        return None
    for name, value in values.items():
        setattr(row, name, value)
    row.updated_at = dt.datetime.now(dt.UTC)
    session.flush()
    return row


def delete_ipo_issue_row(session: Session, issue_id: int) -> bool:
    """Stage an issue deletion whose database cascades remove owned children."""
    row = session.get(IpoIssue, issue_id)
    if row is None:
        return False
    session.delete(row)
    session.flush()
    return True


def insert_ipo_document(
    session: Session, issue_id: int, values: dict[str, Any]
) -> IpoDocument:
    """Register a source under the issue's scoring serialization boundary.

    Args:
        session: Caller-owned transaction.
        issue_id: Owning issue.
        values: Validated document columns.

    Returns:
        Flushed document with its generated id.

    Beginner note:
        Registered DRHP/RHP URLs enter the immutable scoring receipt, so source
        registration invalidates verification even before a PDF is downloaded."""
    advance_ipo_scoring_input_revision(session, issue_id)
    row = IpoDocument(issue_id=issue_id, **values)
    session.add(row)
    session.flush()
    return row


def get_ipo_document(
    session: Session, issue_id: int, document_id: int
) -> IpoDocument | None:
    """Load a document only when both its parent issue and row id match."""
    stmt = select(IpoDocument).where(
        IpoDocument.id == document_id, IpoDocument.issue_id == issue_id
    )
    return session.scalar(stmt)


def get_ipo_document_by_record_hash(
    session: Session, record_hash: str
) -> IpoDocument | None:
    """Find the globally unique IPO-002 filing event fingerprint, if present."""
    return session.scalar(
        select(IpoDocument).where(IpoDocument.record_hash == record_hash)
    )


def get_ipo_document_by_url(session: Session, document_url: str) -> IpoDocument | None:
    """Find the single document already owning a canonical detail URL."""
    return session.scalar(
        select(IpoDocument).where(IpoDocument.document_url == document_url)
    )


def update_ipo_document_values(
    session: Session, document: IpoDocument, values: dict[str, Any]
) -> IpoDocument:
    """Update an owned document, invalidating source changes only.

    Args:
        session: Caller-owned transaction.
        document: Already-owned row to update.
        values: Validated replacement columns.

    Returns:
        The flushed document.

    Beginner note:
        All document mutations acquire the state lock before changing approval
        inputs. Only URL/type changes invalidate scoring provenance. Cache/date
        metadata is not consumed by scoring, so it must serialize with approval
        without making an otherwise unchanged score stale.
    """
    if not lock_ipo_scoring_state(session, document.issue_id):
        raise ValueError("IPO issue is missing its scoring state.")
    if {"document_url", "document_type"}.intersection(values):
        advance_ipo_scoring_input_revision(session, document.issue_id)
    for name, value in values.items():
        setattr(document, name, value)
    session.flush()
    return document


def get_latest_ipo_filing_date(session: Session) -> dt.date | None:
    """Return the global filing-date watermark without loading document rows."""
    return session.scalar(select(func.max(IpoDocument.filing_date)))


def list_ipo_document_rows(session: Session, issue_id: int) -> list[IpoDocument]:
    """List one issue's documents deterministically by type, URL, and id."""
    stmt = (
        select(IpoDocument)
        .where(IpoDocument.issue_id == issue_id)
        .order_by(IpoDocument.document_type.asc(), IpoDocument.document_url.asc(), IpoDocument.id.asc())
    )
    return list(session.scalars(stmt))


def update_ipo_document_row(
    session: Session,
    issue_id: int,
    document_id: int,
    values: dict[str, Any],
) -> IpoDocument | None:
    """Update a parent-scoped document under the source revision boundary.

    Args:
        session: Caller-owned transaction.
        issue_id: Required issue owner.
        document_id: Document to update.
        values: Validated columns; URL/type changes invalidate scoring.

    Returns:
        Flushed document, or None if the ownership lookup fails.

    Beginner note:
        Lock the state before changing source or cache authority. Cache/date
        metadata does not change scoring semantics and therefore takes the lock
        without a scoring revision bump. The revision advances only once the
        row is known to exist, so a missing row cannot stale a verified score.
    """
    if not lock_ipo_scoring_state(session, issue_id):
        raise ValueError("IPO issue is missing its scoring state.")
    changes_provenance = bool({"document_url", "document_type"}.intersection(values))
    row = get_ipo_document(session, issue_id, document_id)
    if row is None:
        return None
    if changes_provenance:
        advance_ipo_scoring_input_revision(session, issue_id)
    for name, value in values.items():
        setattr(row, name, value)
    session.flush()
    return row


def update_ipo_document_cache_if_source_matches(
    session: Session,
    issue_id: int,
    document_id: int,
    *,
    expected_document_url: str,
    expected_document_type: str,
    values: dict[str, Any],
) -> bool:
    """Atomically update cache metadata only for the source that was downloaded.

    The downloader deliberately releases its read transaction during network
    I/O. This compare-and-set closes the resulting time-of-check/time-of-use
    window: a source correction that commits while bytes are in flight makes
    the ``WHERE`` predicate false, so stale bytes cannot be attributed to the
    revised document.
    """
    # Cache identity participates in approval authority even though it is not
    # a semantic scoring input. Serialize it without staling an unchanged score.
    if not lock_ipo_scoring_state(session, issue_id):
        raise ValueError("IPO issue is missing its scoring state.")
    stmt = (
        update(IpoDocument)
        .where(
            IpoDocument.id == document_id,
            IpoDocument.issue_id == issue_id,
            IpoDocument.document_url == expected_document_url,
            IpoDocument.document_type == expected_document_type,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    # SQLAlchemy's Session.execute annotation is the broad Result[Any], while a
    # DML UPDATE concretely returns CursorResult and therefore exposes rowcount.
    result = cast(CursorResult[Any], session.execute(stmt))
    return result.rowcount == 1


def delete_ipo_document_row(session: Session, issue_id: int, document_id: int) -> bool:
    """Delete registered provenance and invalidate verification atomically.

    Args:
        session: Caller-owned transaction.
        issue_id: Required issue owner.
        document_id: Document to remove.

    Returns:
        Whether a parent-scoped row was deleted.

    Beginner note:
        Take the state write boundary before subordinate deletion. A failed
        retention/foreign-key check rolls back the revision too; immutable score
        receipts retain the URLs they originally used. An idempotent delete of a
        missing row takes the lock but leaves the revision (and score) alone."""
    lock_ipo_scoring_state(session, issue_id)
    row = get_ipo_document(session, issue_id, document_id)
    if row is None:
        return False
    advance_ipo_scoring_input_revision(session, issue_id)
    session.delete(row)
    session.flush()
    return True


def insert_ipo_financial(
    session: Session, issue_id: int, values: dict[str, Any]
) -> IpoFinancial:
    """Stage one normalized period under its owning issue and flush its id."""
    row = IpoFinancial(issue_id=issue_id, **values)
    session.add(row)
    session.flush()
    return row


def get_ipo_financial(
    session: Session, issue_id: int, financial_id: int
) -> IpoFinancial | None:
    """Load a financial period only through the parent issue ownership key."""
    stmt = select(IpoFinancial).where(
        IpoFinancial.id == financial_id, IpoFinancial.issue_id == issue_id
    )
    return session.scalar(stmt)


def list_ipo_financial_rows(session: Session, issue_id: int) -> list[IpoFinancial]:
    """List newest periods first, with stable type/id tie breaking."""
    stmt = (
        select(IpoFinancial)
        .where(IpoFinancial.issue_id == issue_id)
        .order_by(
            IpoFinancial.period_end.desc(),
            IpoFinancial.period_type.asc(),
            IpoFinancial.id.asc(),
        )
    )
    return list(session.scalars(stmt))


def update_ipo_financial_row(
    session: Session,
    issue_id: int,
    financial_id: int,
    values: dict[str, Any],
) -> IpoFinancial | None:
    """Replace selected fields on a parent-scoped financial period and flush."""
    row = get_ipo_financial(session, issue_id, financial_id)
    if row is None:
        return None
    for name, value in values.items():
        setattr(row, name, value)
    row.updated_at = dt.datetime.now(dt.UTC)
    session.flush()
    return row


def delete_ipo_financial_row(session: Session, issue_id: int, financial_id: int) -> bool:
    """Stage deletion of one issue-owned period and report whether it existed."""
    row = get_ipo_financial(session, issue_id, financial_id)
    if row is None:
        return False
    session.delete(row)
    session.flush()
    return True


def insert_ipo_manual_extraction(
    session: Session,
    issue_id: int,
    header_values: dict[str, Any],
    period_values: list[dict[str, Any]],
    peer_values: list[dict[str, Any]],
) -> IpoManualExtraction:
    """Stage one complete immutable revision and all of its owned rows.

    Args:
        session: Caller-owned transaction.
        issue_id: Parent issue.
        header_values: Validated immutable extraction header.
        period_values: Complete annual financial child rows.
        peer_values: Approved peer valuation child rows.

    Returns:
        Complete flushed extraction and eager children.

    Beginner note:
    Header, periods, and peers are attached to one SQLAlchemy unit of work and
    flushed together. The caller's session context therefore either commits the
    complete revision or rolls every row back; a half-written form cannot exist.

    Scoring-state note:
        The atomic revision increment acquires the shared state lock before input
        writes or nested savepoints. It commits/rolls back with this evidence;
        unchanged re-observation may reuse history after explicit verification.
    """
    advance_ipo_scoring_input_revision(session, issue_id)
    # SQL arithmetic and the shared transaction make both tokens rollback together.
    session.execute(update(IpoScoringState).where(IpoScoringState.issue_id == issue_id)
                    .values(manual_revision=IpoScoringState.manual_revision + 1)
                    .execution_options(synchronize_session=False))
    row = IpoManualExtraction(issue_id=issue_id, **header_values)
    row.periods = [
        IpoManualFinancialPeriod(**values) for values in period_values
    ]
    row.peers = [IpoManualPeerValuation(**values) for values in peer_values]
    session.add(row)
    session.flush()
    return row


def _manual_extraction_options() -> tuple[Any, ...]:
    """Return eager-load options needed before detached records are built.

    Beginner note:
    The domain layer reads ``row.periods`` and ``row.peers`` after the session has
    closed. ``selectinload`` fetches both child collections up front (one extra query
    each) so that later access does not trigger a lazy load on a now-detached row,
    which SQLAlchemy would raise as a ``DetachedInstanceError``.
    """
    return (
        selectinload(IpoManualExtraction.periods),
        selectinload(IpoManualExtraction.peers),
    )


def get_ipo_manual_extraction(
    session: Session, issue_id: int, extraction_id: int
) -> IpoManualExtraction | None:
    """Load one complete revision only through its parent issue ownership key."""
    stmt = (
        select(IpoManualExtraction)
        .where(
            IpoManualExtraction.id == extraction_id,
            IpoManualExtraction.issue_id == issue_id,
        )
        .options(*_manual_extraction_options())
    )
    return session.scalar(stmt)


def list_ipo_manual_extraction_rows(
    session: Session, issue_id: int
) -> list[IpoManualExtraction]:
    """List immutable revisions newest-first with id as the deterministic tie break."""
    stmt = (
        select(IpoManualExtraction)
        .where(IpoManualExtraction.issue_id == issue_id)
        .order_by(
            IpoManualExtraction.submitted_at.desc(),
            IpoManualExtraction.id.desc(),
        )
        .options(*_manual_extraction_options())
    )
    return list(session.scalars(stmt))


def get_latest_ipo_manual_extraction(
    session: Session, issue_id: int
) -> IpoManualExtraction | None:
    """Load only the newest complete revision for the scoring-data bridge.

    Uses ``LIMIT 1`` with the same ``submitted_at DESC, id DESC`` ordering as
    :func:`list_ipo_manual_extraction_rows`, so "latest" is exactly that list's first
    row -- without materializing the whole append-only history to keep one record.
    """
    stmt = (
        select(IpoManualExtraction)
        .where(IpoManualExtraction.issue_id == issue_id)
        .order_by(
            IpoManualExtraction.submitted_at.desc(),
            IpoManualExtraction.id.desc(),
        )
        .options(*_manual_extraction_options())
        .limit(1)
    )
    return session.scalar(stmt)


def insert_ipo_subscription(
    session: Session, issue_id: int, values: dict[str, Any]
) -> IpoSubscription:
    """Append demand evidence after locking and advancing scoring state.

    Args:
        session: Caller-owned transaction.
        issue_id: Owning issue.
        values: Validated subscription columns.

    Returns:
        The flushed demand snapshot.

    Beginner note:
        A latest-demand change may alter factors or near-close caution flags.
        Advancing before insertion makes publication either see the complete new
        evidence or fail its captured-revision check."""
    advance_ipo_scoring_input_revision(session, issue_id)
    row = IpoSubscription(issue_id=issue_id, **values)
    session.add(row)
    session.flush()
    return row


def get_ipo_subscription(
    session: Session, issue_id: int, subscription_id: int
) -> IpoSubscription | None:
    """Load a subscription snapshot only through its issue ownership scope."""
    stmt = select(IpoSubscription).where(
        IpoSubscription.id == subscription_id,
        IpoSubscription.issue_id == issue_id,
    )
    return session.scalar(stmt)


def list_ipo_subscription_rows(
    session: Session, issue_id: int
) -> list[IpoSubscription]:
    """List demand snapshots newest-first with id as a stable tie break."""
    stmt = (
        select(IpoSubscription)
        .where(IpoSubscription.issue_id == issue_id)
        .order_by(IpoSubscription.captured_at.desc(), IpoSubscription.id.desc())
    )
    return list(session.scalars(stmt))


def update_ipo_subscription_row(
    session: Session,
    issue_id: int,
    subscription_id: int,
    values: dict[str, Any],
) -> IpoSubscription | None:
    """Update demand evidence and its scoring revision in one transaction.

    Args:
        session: Caller-owned transaction.
        issue_id: Required issue owner.
        subscription_id: Snapshot to update.
        values: Validated replacement columns.

    Returns:
        Flushed snapshot or None for an ownership mismatch.

    Beginner note:
        Even editing an older observation conservatively invalidates verification.
        State locks precede row writes, and rollback restores both changes. A
        missing row returns None without advancing the revision."""
    lock_ipo_scoring_state(session, issue_id)
    row = get_ipo_subscription(session, issue_id, subscription_id)
    if row is None:
        return None
    advance_ipo_scoring_input_revision(session, issue_id)
    for name, value in values.items():
        setattr(row, name, value)
    session.flush()
    return row


def delete_ipo_subscription_row(
    session: Session, issue_id: int, subscription_id: int
) -> bool:
    """Delete demand evidence after acquiring the shared state boundary.

    Args:
        session: Caller-owned transaction.
        issue_id: Required issue owner.
        subscription_id: Snapshot to remove.

    Returns:
        Whether a parent-scoped snapshot existed and was deleted.

    Beginner note:
        Removing the latest row makes an older capture authoritative. The revision
        must advance even though this operation inserts no replacement evidence.
        An idempotent delete of a missing row leaves the revision unchanged."""
    lock_ipo_scoring_state(session, issue_id)
    row = get_ipo_subscription(session, issue_id, subscription_id)
    if row is None:
        return False
    advance_ipo_scoring_input_revision(session, issue_id)
    session.delete(row)
    session.flush()
    return True


def get_latest_ipo_subscription(
    session: Session, issue_id: int, *, official_only: bool = False
) -> IpoSubscription | None:
    """Return only the newest demand snapshot for one issue.

    Factor derivation scores QIB demand from the most recent capture, so this
    read mirrors :func:`get_latest_ipo_evaluation_rows`: deterministic ordering
    plus ``LIMIT 1`` instead of materializing the whole capture history.

    ``official_only`` excludes low-confidence (IPO-011 web-sourced) snapshots.

    Beginner note:
        The identifier breaks ties when two captures share a timestamp, making
        “latest” stable on both SQLite and PostgreSQL.
    """
    stmt = select(IpoSubscription).where(IpoSubscription.issue_id == issue_id)
    if official_only:
        # The literal matches the CHECK vocabulary in models.py; the storage
        # layer deliberately does not import the domain enum.
        stmt = stmt.where(IpoSubscription.source_confidence != "low")
    stmt = stmt.order_by(
        IpoSubscription.captured_at.desc(), IpoSubscription.id.desc()
    ).limit(1)
    return session.scalar(stmt)


def insert_ipo_extraction_proposal(
    session: Session, issue_id: int, document_id: int, values: dict[str, Any]
) -> IpoExtractionProposal:
    """Stage one pending AI proposal under its issue and source document.

    Args:
        session: Caller-owned transaction that already holds the owning issue's
            state lock before any proposal insert or subordinate row write.
        issue_id: Parent issue owning the proposal and source.
        document_id: Registered source identifier.
        values: Host-validated proposal fields including its captured baseline.

    Returns:
        Flushed pending proposal, without committing the caller's transaction.

    The caller supplies already validated values; database checks and partial
    unique indexes remain the final lifecycle and concurrency guards.

    Beginner note:
        ``flush`` obtains the generated identifier and runs constraints without
        committing; the caller still owns rollback of the whole workflow. This
        low-level helper does not acquire the issue lock itself. Public submission
        takes it before calling here so approval's final pending cohort cannot
        gain a competing claim between its locked read and evidence commit.
    """
    row = IpoExtractionProposal(issue_id=issue_id, document_id=document_id, **values)
    session.add(row)
    session.flush()
    return row


def try_insert_ipo_extraction_proposal(
    session: Session, issue_id: int, document_id: int, values: dict[str, Any]
) -> IpoExtractionProposal | None:
    """Insert under a savepoint and return ``None`` on a uniqueness race.

    Beginner note:
        A nested transaction rolls back only the losing insert. The surrounding
        caller-owned transaction remains usable and can query the row that won
        the pending/fingerprint race.
    """
    try:
        with session.begin_nested():
            return insert_ipo_extraction_proposal(
                session, issue_id, document_id, values
            )
    except IntegrityError:
        return None


def get_ipo_extraction_proposal(
    session: Session, proposal_id: int
) -> IpoExtractionProposal | None:
    """Load one proposal with its parent issue and document eagerly attached.

    Both parents are many-to-one, so the joined loads add no row fan-out; they
    let the domain layer build a detached record (company name, document URL)
    without lazy loads after the session closes.

    Beginner note:
        The document relationship is optional for reviewed retained history,
        while the issue relationship remains required.
    """
    stmt = (
        select(IpoExtractionProposal)
        .where(IpoExtractionProposal.id == proposal_id)
        .options(
            joinedload(IpoExtractionProposal.issue),
            joinedload(IpoExtractionProposal.document),
        )
    )
    return session.scalar(stmt)


def list_ipo_extraction_proposal_rows(
    session: Session,
    *,
    issue_id: int | None = None,
    status: str | None = None,
) -> list[IpoExtractionProposal]:
    """List proposals newest-first, optionally narrowed by issue or status.

    The dashboard's review queue asks for ``status='pending'`` across all
    issues, while the admin page narrows to one issue; both filters are
    optional so the two callers share one reviewed query.

    Beginner note:
        Eager loading avoids hidden SQL after the repository returns and keeps
        the domain layer independent from SQLAlchemy session lifetime.
    """
    stmt = (
        select(IpoExtractionProposal)
        .order_by(
            IpoExtractionProposal.created_at.desc(), IpoExtractionProposal.id.desc()
        )
        .options(
            joinedload(IpoExtractionProposal.issue),
            joinedload(IpoExtractionProposal.document),
        )
    )
    if issue_id is not None:
        stmt = stmt.where(IpoExtractionProposal.issue_id == issue_id)
    if status is not None:
        stmt = stmt.where(IpoExtractionProposal.status == status)
    return list(session.scalars(stmt))


def get_pending_ipo_extraction_proposal_for_document(
    session: Session, document_id: int
) -> IpoExtractionProposal | None:
    """Find the single pending proposal already queued for one document.

    This read provides a friendly preflight/idempotency result. The partial
    unique index is still authoritative because two callers can both pass a
    read-before-write check; :func:`try_insert_ipo_extraction_proposal` converts
    that database race into a stable domain outcome.

    Beginner note:
        Deterministic ordering is defensive for legacy databases; the current
        schema guarantees at most one matching pending row.
    """
    stmt = (
        select(IpoExtractionProposal)
        .where(
            IpoExtractionProposal.document_id == document_id,
            IpoExtractionProposal.status == "pending",
        )
        .order_by(IpoExtractionProposal.id.desc())
        .limit(1)
    )
    return session.scalar(stmt)


def get_ipo_extraction_proposal_by_semantic_fingerprint(
    session: Session,
    document_id: int,
    semantic_fingerprint: str,
) -> IpoExtractionProposal | None:
    """Find an identical historical proposal for deterministic idempotency.

    Beginner note:
        Reviewed history remains relevant: even after approval or rejection,
        regenerating the same source/model/payload should not create a second
        semantically identical review record.
    """
    stmt = (
        select(IpoExtractionProposal)
        .where(
            IpoExtractionProposal.document_id == document_id,
            IpoExtractionProposal.semantic_fingerprint == semantic_fingerprint,
        )
        .options(
            joinedload(IpoExtractionProposal.issue),
            joinedload(IpoExtractionProposal.document),
        )
        .limit(1)
    )
    return session.scalar(stmt)


def mark_ipo_extraction_proposal_reviewed(
    session: Session, proposal_id: int, values: dict[str, Any]
) -> IpoExtractionProposal | None:
    """Apply reviewer metadata to one still-pending proposal and flush.

    Returning ``None`` both for a missing row and for an already-reviewed row
    makes double-review attempts fail loudly in the domain layer instead of
    silently overwriting the first reviewer's decision.

    Beginner note:
        The ``WHERE status = 'pending'`` clause is a compare-and-set operation.
        Only one concurrent reviewer can change the row, and the caller can
        roll back any manual revision inserted in the same transaction if it
        loses.
    """
    stmt = (
        update(IpoExtractionProposal)
        .where(
            IpoExtractionProposal.id == proposal_id,
            IpoExtractionProposal.status == "pending",
        )
        .values(**values)
        .returning(IpoExtractionProposal.id)
        .execution_options(synchronize_session=False)
    )
    reviewed_id = session.scalar(stmt)
    if reviewed_id is None:
        return None
    session.flush()
    session.expire_all()
    return get_ipo_extraction_proposal(session, reviewed_id)


def insert_ipo_enrichment_signals(
    session: Session, issue_id: int, values_list: list[dict[str, Any]]
) -> list[IpoEnrichmentSignal]:
    """Stage one enrichment batch for an issue as a single unit of work.

    Args:
        session: Caller-owned transaction.
        issue_id: Parent issue.
        values_list: Validated observation columns for a compatibility batch.

    Returns:
        All flushed observations, without committing the caller transaction.

    A SerpAPI collection run produces several signal types at one capture
    instant; inserting them together keeps a partially-persisted batch from
    masquerading as a complete observation set.

    Beginner note:
        This older batch helper remains for compatibility. New collection code
        uses semantic upsert so repeated observations refresh rather than
        accumulate.

    Scoring-state note:
        The atomic revision increment acquires the shared state lock before input
        writes or nested savepoints. It commits/rolls back with this evidence;
        unchanged re-observation may reuse history after explicit verification.
    """
    advance_ipo_scoring_input_revision(session, issue_id)
    rows = [IpoEnrichmentSignal(issue_id=issue_id, **values) for values in values_list]
    session.add_all(rows)
    session.flush()
    return rows


def _get_ipo_enrichment_signal_by_semantic_hash(
    session: Session,
    issue_id: int,
    signal_type: str,
    semantic_hash: str,
) -> IpoEnrichmentSignal | None:
    """Load one semantically identical enrichment observation.

    The identity is scoped by issue and signal type so the same headline can
    independently appear for different issuers or discovery topics.
    """
    stmt = select(IpoEnrichmentSignal).where(
        IpoEnrichmentSignal.issue_id == issue_id,
        IpoEnrichmentSignal.signal_type == signal_type,
        IpoEnrichmentSignal.semantic_hash == semantic_hash,
    )
    return session.scalar(stmt)


def upsert_ipo_enrichment_signal(
    session: Session,
    issue_id: int,
    values: dict[str, Any],
) -> IpoEnrichmentSignal:
    """Preserve first-seen identity and refresh last-seen on identical evidence.

    Args:
        session: Caller-owned transaction.
        issue_id: Parent issue.
        values: Validated observation with semantic identity and aware timestamps.

    Returns:
        The inserted or refreshed semantic observation.

    Beginner note:
        The preflight read is an optimization, not a concurrency guarantee.
        When two collectors race, the unique semantic index selects one row and
        the losing savepoint reloads it before refreshing freshness timestamps.

    Scoring-state note:
        The atomic revision increment acquires the shared state lock before input
        writes or nested savepoints. It commits/rolls back with this evidence;
        unchanged re-observation may reuse history after explicit verification.
    """
    advance_ipo_scoring_input_revision(session, issue_id)
    semantic_hash = str(values["semantic_hash"])
    signal_type = str(values["signal_type"])
    existing = _get_ipo_enrichment_signal_by_semantic_hash(
        session, issue_id, signal_type, semantic_hash
    )
    if existing is None:
        try:
            with session.begin_nested():
                row = IpoEnrichmentSignal(issue_id=issue_id, **values)
                session.add(row)
                session.flush()
                return row
        except IntegrityError:
            existing = _get_ipo_enrichment_signal_by_semantic_hash(
                session, issue_id, signal_type, semantic_hash
            )
            if existing is None:  # pragma: no cover - unrelated DB failure
                raise

    existing_last_seen = existing.last_seen_at
    if existing_last_seen.tzinfo is None:
        existing_last_seen = existing_last_seen.replace(tzinfo=dt.UTC)
    existing_captured = existing.captured_at
    if existing_captured.tzinfo is None:
        existing_captured = existing_captured.replace(tzinfo=dt.UTC)
    existing.last_seen_at = max(existing_last_seen, values["last_seen_at"])
    existing.captured_at = max(existing_captured, values["captured_at"])
    session.flush()
    return existing


def list_ipo_enrichment_signal_rows(
    session: Session,
    issue_id: int,
    *,
    signal_type: str | None = None,
    since: dt.datetime | None = None,
) -> list[IpoEnrichmentSignal]:
    """List enrichment signals newest-first, optionally filtered by type/time.

    Factor derivation only trusts recent GMP observations, so ``since`` lets
    the caller bound staleness in SQL instead of loading dead history.

    Beginner note:
        Rows are observations, not votes. Semantic upsert prevents repeated
        provider results from gaining extra weight, while this query preserves
        their refreshed recency.
    """
    stmt = (
        select(IpoEnrichmentSignal)
        .where(IpoEnrichmentSignal.issue_id == issue_id)
        .order_by(
            IpoEnrichmentSignal.captured_at.desc(), IpoEnrichmentSignal.id.desc()
        )
    )
    if signal_type is not None:
        stmt = stmt.where(IpoEnrichmentSignal.signal_type == signal_type)
    if since is not None:
        stmt = stmt.where(IpoEnrichmentSignal.captured_at >= since)
    return list(session.scalars(stmt))


def _canonical_evaluation_value(name: str, value: Any) -> Any:
    """Represent one receipt field for strict, non-mutating comparison.

    Args:
        name: Persisted column name from a freshly derived candidate payload.
        value: Candidate or stored column value; no caller text is normalized away.

    Returns:
        A stable JSON representation for JSON columns, otherwise the scalar value.

    Raises:
        TypeError: If a JSON field contains a non-serializable value.
        ValueError: If a JSON field contains a circular container.

    Beginner note:
        Sources and missing-factor labels are sets; their order and duplicates do
        not change meaning. Other receipt lists retain their full ordered content.
        Canonical JSON sorts mapping keys and distinguishes booleans from numbers,
        so Python's ``True == 1`` cannot conceal a changed JSON receipt. Scalar
        Decimal comparisons ignore harmless numeric scale without losing precision.
    """
    # Malformed set elements remain uncanonicalized and cannot equal a valid
    # candidate. Never repair or rewrite historical evidence during this check.
    if (
        name in {"source_documents_json", "missing_data_json"}
        and isinstance(value, list)
        and all(isinstance(item, str) for item in value)
    ):
        value = sorted(set(value))
    if name.endswith("_json"):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    return value


def ipo_evaluation_payload_matches(
    score: IpoScore,
    recommendation: IpoRecommendation,
    *,
    score_values: Mapping[str, Any],
    recommendation_values: Mapping[str, Any],
) -> bool:
    """Check every derived persisted field before trusting a historical pair.

    Args:
        score: Historical score returned by the semantic uniqueness boundary.
        recommendation: Its complete paired recommendation.
        score_values: Full candidate factors, total, contribution/breakdown/reason
            receipts, missing labels, model and fingerprint derived by the service.
        recommendation_values: Full candidate verdict, confidence, reasons, missing
            labels, cautions and source provenance derived by the service.

    Returns:
        True only when all candidate payload fields agree with persisted content.

    Raises:
        TypeError: If candidate or stored JSON cannot be serialized.
        ValueError: If candidate or stored JSON contains a circular container.

    Beginner note:
        The legacy API lets callers assert a model/fingerprint, so uniqueness is
        not proof that its scorecard was derived from those inputs. Publication
        calls this under the state lock and rejects a mismatch before selecting
        or verifying the pair. IDs and calculation/verification times are absent
        from candidate payloads and must never make legitimate A-B-A reuse fail.
        This helper reads loaded values only and never edits historical receipts.
    """
    return all(
        _canonical_evaluation_value(name, getattr(row, name)) == _canonical_evaluation_value(name, value)
        for row, values in ((score, score_values), (recommendation, recommendation_values))
        for name, value in values.items()
    )


def insert_ipo_evaluation(
    session: Session,
    issue_id: int,
    score_values: dict[str, Any],
    recommendation_values: dict[str, Any],
) -> tuple[IpoScore, IpoRecommendation, bool]:
    """Insert one evaluation or return the concurrent semantic winner.

    The partial unique index is the final race boundary. A savepoint keeps a
    losing insert from aborting the caller-owned transaction, after which the
    already-committed winner is loaded as the stable result.

    Beginner note:
        Score and recommendation are flushed together through their ORM
        relationship. A failed child insert or lost fingerprint race cannot
        leave an orphan score committed.
    """
    score = IpoScore(issue_id=issue_id, **score_values)
    recommendation = IpoRecommendation(score=score, **recommendation_values)
    try:
        with session.begin_nested():
            session.add_all([score, recommendation])
            session.flush()
        return score, recommendation, True
    except IntegrityError:
        fingerprint = score_values.get("inputs_fingerprint")
        model_version = score_values.get("model_version")
        if not fingerprint or not model_version:
            raise
        existing = get_ipo_evaluation_rows_by_fingerprint(
            session,
            issue_id,
            model_version=str(model_version),
            inputs_fingerprint=str(fingerprint),
        )
        if existing is None:
            raise
        return existing[0], existing[1], False


def get_ipo_evaluation_rows_by_fingerprint(
    session: Session,
    issue_id: int,
    *,
    model_version: str,
    inputs_fingerprint: str,
) -> tuple[IpoScore, IpoRecommendation] | None:
    """Load the unique complete evaluation for one semantic input snapshot.

    Beginner note:
        A score without its one-to-one recommendation is not a valid public
        evaluation, so the inner join deliberately ignores orphaned partial
        history.
    """
    stmt = (
        select(IpoScore, IpoRecommendation)
        .join(IpoRecommendation, IpoRecommendation.score_id == IpoScore.id)
        .where(
            IpoScore.issue_id == issue_id,
            IpoScore.model_version == model_version,
            IpoScore.inputs_fingerprint == inputs_fingerprint,
        )
        .options(joinedload(IpoScore.issue))
    )
    row = session.execute(stmt).one_or_none()
    return (row[0], row[1]) if row is not None else None


def get_ipo_evaluation_rows(
    session: Session, issue_id: int, score_id: int
) -> tuple[IpoScore, IpoRecommendation] | None:
    # ``joinedload(IpoScore.issue)`` eager-loads the parent issue so the domain
    # layer can read ``score.issue.company_name`` without a follow-up SELECT.
    # The issue is many-to-one, so this adds no row fan-out to the result.
    """Load one complete evaluation pair, rejecting orphaned partial history."""
    stmt = (
        select(IpoScore, IpoRecommendation)
        .join(IpoRecommendation, IpoRecommendation.score_id == IpoScore.id)
        .where(IpoScore.issue_id == issue_id, IpoScore.id == score_id)
        .options(joinedload(IpoScore.issue))
    )
    row = session.execute(stmt).one_or_none()
    return (row[0], row[1]) if row is not None else None


def list_ipo_evaluation_rows(
    session: Session, issue_id: int
) -> list[tuple[IpoScore, IpoRecommendation]]:
    """List complete evaluation pairs newest-first for one issue."""
    stmt = (
        select(IpoScore, IpoRecommendation)
        .join(IpoRecommendation, IpoRecommendation.score_id == IpoScore.id)
        .where(IpoScore.issue_id == issue_id)
        .order_by(IpoScore.scored_at.desc(), IpoScore.id.desc())
        .options(joinedload(IpoScore.issue))
    )
    return [(row[0], row[1]) for row in session.execute(stmt)]


def get_latest_ipo_evaluation_rows(
    session: Session, issue_id: int
) -> tuple[IpoScore, IpoRecommendation] | None:
    """Return only the newest score/recommendation pair for one issue.

    Evaluation history is append-only and can grow without bound, so the
    "latest recommendation" read uses ``LIMIT 1`` with the same deterministic
    ordering as :func:`list_ipo_evaluation_rows` instead of materializing the
    whole history just to keep its first row.
    """
    stmt = (
        select(IpoScore, IpoRecommendation)
        .join(IpoRecommendation, IpoRecommendation.score_id == IpoScore.id)
        .where(IpoScore.issue_id == issue_id)
        .order_by(IpoScore.scored_at.desc(), IpoScore.id.desc())
        .options(joinedload(IpoScore.issue))
        .limit(1)
    )
    row = session.execute(stmt).one_or_none()
    return (row[0], row[1]) if row is not None else None


def delete_ipo_evaluation_row(session: Session, issue_id: int, score_id: int) -> bool:
    """Delete one score so the database cascade removes its paired verdict."""
    rows = get_ipo_evaluation_rows(session, issue_id, score_id)
    if rows is None:
        return False
    score, _recommendation = rows
    session.delete(score)
    session.flush()
    return True
