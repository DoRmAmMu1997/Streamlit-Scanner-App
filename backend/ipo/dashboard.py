"""IPO-007: assemble the read-only dashboard snapshot from stored evidence.

The Streamlit page renders whatever this module returns and nothing else, so
every rule about what the dashboard shows lives here, Streamlit-free and unit
testable: which issues belong to which section, what counts as missing data,
and which factors are surfaced as an issue's top strengths and risks.

Beginner note:
Everything here is a repository *read*. No network call, no scoring, and no
writes happen while building a snapshot — the compute pass is the
``run_ipo_screener`` job (or the dashboard's explicit re-score action), never
a page render. That is the same read-page/compute-job split the validation
dashboard established.
"""

from __future__ import annotations

import datetime as dt
import logging
import threading
import weakref
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from backend.ipo.models import (
    IpoEvaluationRecord,
    IpoExtractionProposalStatus,
    IpoStatus,
    IpoValidationError,
    Recommendation,
    ScoreBreakdownItem,
)
from backend.ipo.repository import (
    IpoNotFoundError,
    SessionFactory,
    list_documents,
    list_enrichment_signals,
    list_extraction_proposals,
    list_issues,
    list_scoring_states,
    list_subscriptions,
)
from backend.ipo.scoring.score_model import PDF_WEIGHTS
from backend.ipo.scoring.service import classify_current_evaluation, get_current_evaluation
from backend.ipo.scoring.state import (
    IpoCurrentEvaluation,
    IpoScoringConflictError,
    IpoScoringSnapshot,
    IpoScoringStateRecord,
    normalize_scoring_time,
)
from backend.storage import session_scope

logger = logging.getLogger(__name__)

# Selection thresholds for the strengths/risks columns: a factor earning at
# least 75% of its weight is a headline strength; one earning 35% or less is a
# headline risk. Missing factors are excluded — they belong to missing_data.
_POSITIVE_RATIO = Decimal("0.75")
_RISK_RATIO = Decimal("0.35")
_TOP_N = 3


@dataclass(frozen=True)
class IpoDashboardRow:
    """Hold everything one dashboard card or table row needs.

    Beginner note:
        This deliberately denormalized record keeps Streamlit simple and
        read-only. The UI does not need to know how documents, proposals,
        enrichment, or evaluations relate in the database, and therefore
        cannot accidentally perform network work or recompute a verdict while
        rendering.
    """

    issue_id: int
    company_name: str
    issue_status: IpoStatus
    score: Decimal | None
    recommendation: str | None
    recommendation_type: str | None
    confidence: str | None
    top_positives: tuple[str, ...]
    top_risks: tuple[str, ...]
    missing_data: tuple[str, ...]
    triggered_flags: tuple[str, ...]
    reasons: tuple[str, ...]
    source_documents: tuple[str, ...]
    last_updated: dt.datetime | None
    has_manual_profile: bool
    pending_proposals: int
    documents_downloaded: int
    documents_total: int
    breakdown: tuple[ScoreBreakdownItem, ...] = ()
    evaluation_stale: bool = False
    calculated_at: dt.datetime | None = None
    last_verified_at: dt.datetime | None = None


@dataclass(frozen=True)
class IpoDashboardSnapshot:
    """Represent one timestamped, immutable dashboard read model.

    Beginner note:
        Section helpers filter this same tuple instead of independently
        querying storage. A user therefore sees one coherent view even if a
        background screening job writes newer evidence while the page is open.
    """

    generated_at: dt.datetime
    rows: tuple[IpoDashboardRow, ...]
    # Issues omitted because their evidence could not be verified during this
    # render (a writer kept changing it, or its state is damaged). They are
    # not shown with an uncertified verdict; the page asks the user to refresh.
    unverified_issue_ids: tuple[int, ...] = ()


# Detached evidence snapshots reused across renders, per session factory, so a
# test database or a second engine can never be served another one's evidence.
# A snapshot is reused only while its issue's full state tuple is unchanged:
# every scoring-input writer advances input_revision, so an equal tuple proves
# the committed evidence is the same. Freshness is still recomputed at each
# render's own clock, so time-only GMP expiry is never cached.
_SNAPSHOT_CACHE: weakref.WeakKeyDictionary[Any, dict[int, IpoScoringSnapshot]] = weakref.WeakKeyDictionary()
_SNAPSHOT_CACHE_LOCK = threading.Lock()


def _cached_snapshot(
    session_factory: SessionFactory, issue_id: int, state: IpoScoringStateRecord | None
) -> IpoScoringSnapshot | None:
    """Return a cached snapshot only when its state matches the committed state."""
    if state is None:
        return None
    with _SNAPSHOT_CACHE_LOCK:
        try:
            cached = _SNAPSHOT_CACHE.get(session_factory, {}).get(issue_id)
        except TypeError:  # factory cannot be weakly referenced: never cache
            return None
    return cached if cached is not None and cached.state == state else None


def _remember_snapshot(session_factory: SessionFactory, snapshot: object) -> None:
    """Cache a verified-pointer snapshot; skip anything else.

    Beginner note:
        Only snapshots with a selected current score are cached. Without one,
        the snapshot falls back to the newest *historical* row, and inserting
        or deleting history does not change the state tuple, so caching it
        could show a deleted or superseded receipt.
    """
    if not isinstance(snapshot, IpoScoringSnapshot) or snapshot.state.current_score_id is None:
        return
    with _SNAPSHOT_CACHE_LOCK:
        try:
            _SNAPSHOT_CACHE.setdefault(session_factory, {})[snapshot.inputs.issue.id] = snapshot
        except TypeError:  # factory cannot be weakly referenced: never cache
            return


def _current_for_issue(
    issue_id: int,
    *,
    now: dt.datetime,
    state: IpoScoringStateRecord | None,
    session_factory: SessionFactory,
) -> IpoCurrentEvaluation:
    """Classify one issue, reusing its detached evidence while state is unchanged."""
    cached = _cached_snapshot(session_factory, issue_id, state)
    if cached is not None:
        # Re-stamp the business clock: ratios and debt evidence do not depend
        # on it, but GMP freshness and the near-close window do.
        return classify_current_evaluation(replace(cached, inputs=replace(cached.inputs, as_of=now)))
    current = get_current_evaluation(issue_id, as_of=now, session_factory=session_factory)
    _remember_snapshot(session_factory, current.snapshot)
    return current


def top_positive_and_risk_reasons(
    evaluation: IpoEvaluationRecord,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Rank factor contributions into headline strengths and risks.

    Beginner note:
        The stored ``contributions`` receipt already carries each factor's
        weighted points, so this is pure arithmetic against ``PDF_WEIGHTS`` —
        no re-scoring. A missing factor contributes zero but is *not* labeled
        a risk here, because "we could not check" (missing_data) and "we
        checked and it is weak" are deliberately different messages.
    """
    missing = set(evaluation.result.missing_data)
    positives: list[tuple[Decimal, int, str]] = []
    risks: list[tuple[Decimal, int, str]] = []
    for factor_order, (name, weight) in enumerate(PDF_WEIGHTS.items()):
        if name in missing:
            continue
        contribution = evaluation.contributions.get(name)
        if contribution is None:
            continue
        ratio = contribution / Decimal(weight)
        label = f"{name.replace('_', ' ')} ({contribution}/{weight})"
        if ratio >= _POSITIVE_RATIO:
            positives.append((contribution, factor_order, label))
        elif ratio <= _RISK_RATIO:
            lost_points = Decimal(weight) - contribution
            risks.append((lost_points, factor_order, label))
    positives.sort(key=lambda item: (-item[0], item[1]))
    risks.sort(key=lambda item: (-item[0], item[1]))
    return (
        tuple(label for _points, _order, label in positives[:_TOP_N]),
        tuple(label for _points, _order, label in risks[:_TOP_N]),
    )


def _row_for_issue(
    issue: Any,
    *,
    now: dt.datetime,
    session_factory: SessionFactory,
    state: IpoScoringStateRecord | None = None,
) -> IpoDashboardRow:
    """Denormalize one issue's stored state into a display-ready row.

    Args:
        issue: Issue identity from the inventory; scoring fields are reread together.
        now: Shared aware UTC render instant for semantic time-eligibility checks.
        session_factory: Caller-owned repository transaction factory.
        state: This render's committed scoring state for the issue, used only to
            decide whether a cached evidence snapshot is still current.

    Returns:
        Current or explicitly stale historical content with separate calculation,
        verification and overall display-activity timestamps.

    Raises:
        IpoScoringConflictError: If all three current-read assembly attempts conflict.
        IpoNotFoundError: If the issue disappears during current or display reads.
        ValueError: If now has no timezone offset.

    Beginner note:
        ``last_updated`` considers every evidence source, while
        ``evaluation_stale`` asks the narrower question: does the revision, model and
        semantic fingerprint still match at this render time? Keeping both concepts
        explicit prevents a fresh-looking timestamp from hiding an old verdict.
    """
    current = _current_for_issue(issue.id, now=now, state=state, session_factory=session_factory)
    issue = current.snapshot.inputs.issue
    profile = current.snapshot.inputs.profile
    documents = [
        document
        for document in list_documents(issue.id, session_factory=session_factory)
        if document.document_type in {"drhp", "rhp"}
    ]
    downloaded = sum(1 for document in documents if document.content_sha256)
    proposals = list_extraction_proposals(
        issue_id=issue.id,
        session_factory=session_factory,
    )
    pending_proposals = sum(
        proposal.status is IpoExtractionProposalStatus.PENDING
        for proposal in proposals
    )
    subscriptions = list_subscriptions(
        issue.id, session_factory=session_factory
    )
    enrichment = list_enrichment_signals(
        issue.id, session_factory=session_factory
    )
    evaluation = current.evaluation
    source_documents = current.snapshot.inputs.source_documents
    evidence_times = [
        value
        for value in (
            getattr(issue, "updated_at", None),
            *(
                max(
                    (
                        value
                        for value in (
                            getattr(document, "created_at", None),
                            getattr(document, "downloaded_at", None),
                        )
                        if value is not None
                    ),
                    default=None,
                )
                for document in documents
            ),
            getattr(profile, "submitted_at", None),
            *(
                proposal.reviewed_at or proposal.created_at
                for proposal in proposals
            ),
            *(
                max(subscription.captured_at, subscription.created_at)
                for subscription in subscriptions
            ),
            *(
                signal.last_seen_at
                or signal.captured_at
                or signal.created_at
                for signal in enrichment
            ),
        )
        if value is not None
    ]
    latest_evidence_at = max(evidence_times, default=None)
    evaluation_stale = not current.fresh
    last_updated = max(
        (
            value
            for value in (
                latest_evidence_at,
                current.last_verified_at,
                evaluation.scored_at if evaluation is not None else None,
            )
            if value is not None
        ),
        default=None,
    )

    if evaluation is None:
        return IpoDashboardRow(
            issue_id=issue.id,
            company_name=issue.company_name,
            issue_status=issue.status,
            score=None,
            recommendation=None,
            recommendation_type=None,
            confidence=None,
            top_positives=(),
            top_risks=(),
            missing_data=(),
            triggered_flags=(),
            reasons=(),
            source_documents=source_documents,
            last_updated=last_updated,
            has_manual_profile=profile is not None,
            pending_proposals=pending_proposals,
            documents_downloaded=downloaded,
            documents_total=len(documents),
            evaluation_stale=False,
        )

    result = evaluation.result
    positives, risks = top_positive_and_risk_reasons(evaluation)
    return IpoDashboardRow(
        issue_id=issue.id,
        company_name=issue.company_name,
        issue_status=issue.status,
        score=result.score,
        recommendation=result.recommendation.value,
        recommendation_type=result.recommendation_type,
        confidence=result.confidence.value,
        top_positives=positives,
        top_risks=risks,
        missing_data=result.missing_data,
        triggered_flags=tuple(
            flag.name
            for flag in result.caution_flags
            if flag.status.value == "triggered"
        ),
        reasons=result.reasons,
        source_documents=tuple(
            dict.fromkeys((*source_documents, *result.source_documents))
        ),
        last_updated=last_updated,
        has_manual_profile=profile is not None,
        pending_proposals=pending_proposals,
        documents_downloaded=downloaded,
        documents_total=len(documents),
        breakdown=result.breakdown,
        evaluation_stale=evaluation_stale,
        calculated_at=evaluation.scored_at,
        last_verified_at=current.last_verified_at,
    )


def build_dashboard_snapshot(
    *,
    now: dt.datetime | None = None,
    session_factory: SessionFactory = session_scope,
) -> IpoDashboardSnapshot:
    """Read every issue's stored state into one display-ready snapshot.

    Args:
        now: Optional aware render clock; defaults to the current UTC instant.
        session_factory: Transaction factory used only for repository reads.

    Returns:
        Immutable rows classified at the same business-time instant, plus the
        IDs of issues that could not be verified during this render.

    Raises:
        ValueError: If now has no timezone offset; supply an aware instant.

    Beginner note:
        The per-issue reads are simple repository calls rather than one big
        join because the IPO universe is dozens of issues, not thousands; the
        page rebuilds actionable snapshots each render with one UTC clock.
        A TTL alone cannot detect another session writing or GMP expiring, so
        reuse is keyed on the committed state tuple instead (see
        ``_SNAPSHOT_CACHE``). One issue's race is isolated: an issue deleted
        after the inventory read drops out, and one whose evidence kept
        changing (or whose state is damaged) is listed in
        ``unverified_issue_ids`` instead of failing the whole page.
    """
    when = normalize_scoring_time(now) if now is not None else dt.datetime.now(dt.UTC)
    states = list_scoring_states(session_factory=session_factory)
    rows: list[IpoDashboardRow] = []
    unverified: list[int] = []
    for issue in list_issues(session_factory=session_factory):
        try:
            rows.append(
                _row_for_issue(issue, now=when, session_factory=session_factory, state=states.get(issue.id))
            )
        except IpoNotFoundError:
            # Deleted after the inventory read: it is simply no longer listed.
            continue
        except (IpoScoringConflictError, IpoValidationError) as exc:
            # Never show an uncertified verdict; record a safe identifier only.
            logger.warning("IPO issue %s could not be verified for the dashboard (%s).", issue.id, type(exc).__name__)
            unverified.append(issue.id)
    return IpoDashboardSnapshot(generated_at=when, rows=tuple(rows), unverified_issue_ids=tuple(unverified))


def section_available_filings(snapshot: IpoDashboardSnapshot) -> tuple[IpoDashboardRow, ...]:
    """Return the complete filing inventory, whatever each row's state.

    Beginner note:
        This is the unfiltered source-of-truth view; rows are not dropped merely
        because extraction or scoring has not completed.
    """
    return snapshot.rows


def section_open(snapshot: IpoDashboardSnapshot) -> tuple[IpoDashboardRow, ...]:
    """Return issues whose persisted lifecycle status says the book is open.

    Beginner note:
        The function does not infer dates during rendering. Lifecycle updates
        belong to ingestion jobs, which keeps dashboard output deterministic.
    """
    return tuple(row for row in snapshot.rows if row.issue_status is IpoStatus.OPEN)


def section_upcoming(snapshot: IpoDashboardSnapshot) -> tuple[IpoDashboardRow, ...]:
    """Return RHP-stage issues expected to open next.

    Beginner note:
        An RHP is the later filing stage used here as the explicit signal for
        “upcoming”; this helper does not guess from issuer text or web results.
    """
    return tuple(
        row for row in snapshot.rows if row.issue_status is IpoStatus.RHP_FILED
    )


def section_drhp_watchlist(snapshot: IpoDashboardSnapshot) -> tuple[IpoDashboardRow, ...]:
    """Return early DRHP-stage filings worth tracking before an RHP lands.

    Beginner note:
        Keeping this stage separate prevents early, incomplete filings from
        being presented as open or immediately upcoming issues.
    """
    return tuple(
        row for row in snapshot.rows if row.issue_status is IpoStatus.DRHP_FILED
    )


def section_recommended(snapshot: IpoDashboardSnapshot) -> tuple[IpoDashboardRow, ...]:
    """Return issues whose latest stored verdict is binary Recommended.

    Beginner note:
        Filtering uses the stored evaluation only. It never recalculates a
        score. Stale evaluations remain visible in history/all-issues only,
        and enter the review queue for an explicit re-score.
    """
    return tuple(
        row
        for row in snapshot.rows
        if not row.evaluation_stale and row.recommendation == Recommendation.RECOMMENDED.value
    )


def section_not_recommended(snapshot: IpoDashboardSnapshot) -> tuple[IpoDashboardRow, ...]:
    """Return issues whose latest stored verdict is binary Not Recommended.

    Beginner note:
        Unscored issues are intentionally absent rather than being treated as
        negative recommendations; “unknown” and “not recommended” are distinct
        states.
    """
    return tuple(
        row
        for row in snapshot.rows
        if not row.evaluation_stale and row.recommendation == Recommendation.NOT_RECOMMENDED.value
    )


def section_missing_data_queue(snapshot: IpoDashboardSnapshot) -> tuple[IpoDashboardRow, ...]:
    """Issues blocked on evidence: the admin's work queue.

    Beginner note:
        An issue lands here when any step of the evidence chain is incomplete:
        no verified manual profile yet, no downloaded prospectus, a factor the
        verdict flagged as missing, or an AI proposal waiting for review.
    """
    return tuple(
        row
        for row in snapshot.rows
        if not row.has_manual_profile
        or row.documents_downloaded == 0
        or row.missing_data
        or row.pending_proposals > 0
        or row.evaluation_stale
    )
