"""Own IPO transactions while exposing only detached, typed domain records.

Storage helpers below this module return SQLAlchemy rows. Public callers never
receive those session-bound objects: adapters convert validated DTOs into column
values and convert ORM rows back into frozen records before the session closes.
This is also the orchestration home for operations spanning scoring, downloads,
auditing, or multiple tables.

Beginner note:
The caller owns a transaction through ``session_factory`` and this module owns
the workflow around it. Keeping SQL construction in ``backend.storage`` means a
new UI, CLI, or test can reuse the same ownership and provenance checks without
learning SQLAlchemy or accidentally returning a session-bound ORM object.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
from collections.abc import Callable, Collection, Mapping
from contextlib import suppress
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from backend.audit import record_audit_event
from backend.config import get_settings
from backend.ipo.approval import (
    IpoAuthorityDecision,
    IpoManualEditContext,
    current_document_id,
    has_conflicting_current_terms,
    same_source,
)
from backend.ipo.documents.downloader import (
    IpoDocumentDownloadError,
    IpoDocumentDownloadErrorCode,
    IpoDocumentDownloadResult,
    download_document_file,
    verify_cached_document_file,
)
from backend.ipo.financials.ratio_engine import IpoRatioAnalysis, calculate_ipo_ratios
from backend.ipo.manual_extraction import (
    IpoAmountUnit,
    IpoManualExtractionData,
    IpoManualExtractionRecord,
    IpoManualPeriodData,
    IpoPeerMetric,
    IpoPeerValuationData,
    IpoShareUnit,
)
from backend.ipo.models import (
    CitedFinancialFact,
    CitedTextEvidence,
    Confidence,
    FinancialPeriodType,
    IpoCautionFlag,
    IpoCautionFlagReport,
    IpoCautionFlagStatus,
    IpoDocumentData,
    IpoDocumentParseStatus,
    IpoDocumentRecord,
    IpoEnrichmentBatchUsability,
    IpoEnrichmentSignalData,
    IpoEnrichmentSignalRecord,
    IpoEnrichmentSignalType,
    IpoEvaluationRecord,
    IpoEvidenceAuthority,
    IpoExtractionProposalRecord,
    IpoExtractionProposalStatus,
    IpoFilingData,
    IpoFinancialData,
    IpoFinancialRecord,
    IpoIngestionSummary,
    IpoIssueData,
    IpoIssueRecord,
    IpoIssueType,
    IpoRecommendationResult,
    IpoScoreInput,
    IpoStatus,
    IpoSubscriptionData,
    IpoSubscriptionRecord,
    IpoValidationError,
    Recommendation,
    ScoreBreakdownItem,
)
from backend.ipo.scoring.recommendation import build_recommendation
from backend.ipo.scoring.score_model import score_ipo
from backend.ipo.scoring.state import (
    IpoReceiptDerivationChangedError,
    IpoScoringConflictError,
    IpoScoringSnapshot,
    IpoScoringStateRecord,
    normalize_scoring_time,
    pause_before_retry,
)
from backend.observability import (
    EVENT_IPO_DOCUMENT_DOWNLOAD_COMPLETED,
    EVENT_IPO_DOCUMENT_DOWNLOAD_FAILED,
    EVENT_IPO_EXTRACTION_PROPOSAL_REVIEWED,
    EVENT_IPO_MANUAL_EXTRACTION_SUBMITTED,
    log_event,
)
from backend.scanning.result_contract import normalize_secret_safe_json
from backend.security import redact_text
from backend.storage import SessionFactory, session_scope
from backend.storage.ipo_repository import (
    delete_ipo_document_row,
    delete_ipo_evaluation_row,
    delete_ipo_financial_row,
    delete_ipo_issue_row,
    delete_ipo_subscription_row,
    get_ipo_document,
    get_ipo_document_by_record_hash,
    get_ipo_document_by_url,
    get_ipo_evaluation_rows,
    get_ipo_evaluation_rows_by_fingerprint,
    get_ipo_extraction_proposal,
    get_ipo_extraction_proposal_by_semantic_fingerprint,
    get_ipo_financial,
    get_ipo_issue,
    get_ipo_issue_by_sebi_key,
    get_ipo_manual_extraction,
    get_ipo_manual_revision,
    get_ipo_scoring_state_values,
    get_ipo_subscription,
    get_latest_ipo_evaluation_rows,
    get_latest_ipo_filing_date,
    get_latest_ipo_manual_extraction,
    get_latest_ipo_subscription,
    get_pending_ipo_extraction_proposal_for_document,
    insert_ipo_document,
    insert_ipo_evaluation,
    insert_ipo_financial,
    insert_ipo_issue,
    insert_ipo_manual_extraction,
    insert_ipo_subscription,
    ipo_evaluation_payload_matches,
    list_ipo_document_rows,
    list_ipo_enrichment_signal_rows,
    list_ipo_evaluation_rows,
    list_ipo_extraction_proposal_rows,
    list_ipo_financial_rows,
    list_ipo_issue_rows,
    list_ipo_manual_extraction_rows,
    list_ipo_scoring_state_values,
    list_ipo_subscription_rows,
    list_unclaimed_ipo_issues_by_company_name,
    lock_ipo_scoring_state,
    mark_ipo_extraction_proposal_reviewed,
    select_ipo_current_evaluation,
    try_insert_ipo_extraction_proposal,
    update_ipo_document_cache_if_source_matches,
    update_ipo_document_values,
    update_ipo_financial_row,
    update_ipo_issue_row,
    update_ipo_subscription_row,
    upsert_ipo_enrichment_signal,
)

DocumentDownloader = Callable[..., IpoDocumentDownloadResult]
AuditRecorder = Callable[..., bool]

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from backend.ipo.scoring.factor_derivation import IpoFactorInputs


class IpoNotFoundError(LookupError):
    """Distinguish an absent parent/child row from invalid submitted data."""


class IpoProposalConflictError(IpoValidationError):
    """Represent a stable idempotency outcome for proposal races.

    Beginner note:
        A uniqueness conflict is an expected concurrent outcome, not a broken
        database. The short code lets batch orchestration report “already
        pending” or “identical proposal” without parsing backend-specific
        integrity-error text.
    """

    def __init__(self, code: str, message: str) -> None:
        """Store a batch-safe code while retaining validation-error compatibility."""
        super().__init__(message)
        self.code = code


def _utc(value: dt.datetime) -> dt.datetime:
    """Return a timezone-aware UTC timestamp from either database dialect.

    SQLite may return a timezone-aware column as a naive value, whereas
    PostgreSQL preserves its offset. Treating a naive persisted value as UTC
    keeps detached records consistent without applying the host timezone.
    """
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)


def _issue_values(data: IpoIssueData) -> dict[str, Any]:
    """Translate a validated issue DTO into primitive ORM column values."""
    return {
        "company_name": data.company_name,
        "sebi_company_key": data.sebi_company_key,
        "issue_type": data.issue_type.value,
        "status": data.status.value,
        "open_date": data.open_date,
        "close_date": data.close_date,
        "price_band_low": data.price_band_low,
        "price_band_high": data.price_band_high,
        "lot_size": data.lot_size,
        "fresh_issue_amount": data.fresh_issue_amount,
        "ofs_amount": data.ofs_amount,
        "source_url": data.source_url,
        "source_confidence": data.source_confidence.value,
    }


def _issue_record(row: Any) -> IpoIssueRecord:
    """Detach one issue ORM row and restore enums, money, and UTC types."""
    return IpoIssueRecord(
        id=row.id,
        company_name=row.company_name,
        issue_type=IpoIssueType(row.issue_type),
        status=IpoStatus(row.status),
        open_date=row.open_date,
        close_date=row.close_date,
        price_band_low=row.price_band_low,
        price_band_high=row.price_band_high,
        lot_size=row.lot_size,
        fresh_issue_amount=row.fresh_issue_amount,
        ofs_amount=row.ofs_amount,
        source_url=row.source_url,
        sebi_company_key=row.sebi_company_key,
        source_confidence=Confidence(row.source_confidence),
        created_at=_utc(row.created_at),
        updated_at=_utc(row.updated_at),
    )


def create_issue(
    data: IpoIssueData, *, session_factory: SessionFactory = session_scope
) -> IpoIssueRecord:
    """Create one issue and return a detached typed record."""
    with session_factory() as session:
        return _issue_record(insert_ipo_issue(session, _issue_values(data)))


def get_issue(
    issue_id: int, *, session_factory: SessionFactory = session_scope
) -> IpoIssueRecord | None:
    """Return one issue or ``None`` when absent."""
    with session_factory() as session:
        row = get_ipo_issue(session, issue_id)
        return _issue_record(row) if row is not None else None


def list_issues(*, session_factory: SessionFactory = session_scope) -> list[IpoIssueRecord]:
    """List issues by newest open date, then company name and id."""
    with session_factory() as session:
        return [_issue_record(row) for row in list_ipo_issue_rows(session)]


def update_issue(
    issue_id: int,
    data: IpoIssueData,
    *,
    session_factory: SessionFactory = session_scope,
) -> IpoIssueRecord:
    """Replace mutable facts for one issue; raise when the id is absent."""
    with session_factory() as session:
        row = update_ipo_issue_row(session, issue_id, _issue_values(data))
        if row is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        return _issue_record(row)


def delete_issue(
    issue_id: int, *, session_factory: SessionFactory = session_scope
) -> bool:
    """Delete an issue and all children; return false when already absent."""
    with session_factory() as session:
        return delete_ipo_issue_row(session, issue_id)


def _document_values(data: IpoDocumentData) -> dict[str, Any]:
    """Map source metadata without accepting caller-supplied cache provenance.

    Hash/path/status fields are intentionally absent: only the trusted downloader
    may produce them after validating the actual response bytes.
    """
    return {
        "document_type": data.document_type,
        "document_url": data.document_url,
        "source_url": data.source_url,
        "source_confidence": data.source_confidence.value,
        "filing_date": data.filing_date,
        "record_hash": data.record_hash,
    }


def _document_record(row: Any) -> IpoDocumentRecord:
    """Detach one ORM document row into the public immutable domain record."""
    return IpoDocumentRecord(
        id=row.id,
        issue_id=row.issue_id,
        document_type=row.document_type,
        document_url=row.document_url,
        source_url=row.source_url,
        source_confidence=Confidence(row.source_confidence),
        filing_date=row.filing_date,
        record_hash=row.record_hash,
        content_sha256=row.content_sha256,
        downloaded_at=_utc(row.downloaded_at) if row.downloaded_at is not None else None,
        file_path=row.file_path,
        page_count=row.page_count,
        parse_status=IpoDocumentParseStatus(row.parse_status),
        created_at=_utc(row.created_at),
    )


def create_document(
    issue_id: int,
    data: IpoDocumentData,
    *,
    session_factory: SessionFactory = session_scope,
) -> IpoDocumentRecord:
    """Register source metadata under an existing issue and return it detached.

    The parent check produces a domain-level not-found error instead of leaking
    a database foreign-key exception to callers.
    """
    with session_factory() as session:
        if get_ipo_issue(session, issue_id) is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        return _document_record(insert_ipo_document(session, issue_id, _document_values(data)))


def get_document(
    issue_id: int,
    document_id: int,
    *,
    session_factory: SessionFactory = session_scope,
) -> IpoDocumentRecord | None:
    """Return one document only when both its issue and document ids match."""
    with session_factory() as session:
        row = get_ipo_document(session, issue_id, document_id)
        return _document_record(row) if row is not None else None


def list_documents(
    issue_id: int, *, session_factory: SessionFactory = session_scope
) -> list[IpoDocumentRecord]:
    """List a known issue's documents in stable type, URL, and id order."""
    with session_factory() as session:
        if get_ipo_issue(session, issue_id) is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        return [_document_record(row) for row in list_ipo_document_rows(session, issue_id)]


def update_document(
    issue_id: int,
    document_id: int,
    data: IpoDocumentData,
    *,
    session_factory: SessionFactory = session_scope,
) -> IpoDocumentRecord:
    """Replace source facts and invalidate provenance when source identity changes."""
    with session_factory() as session:
        existing = get_ipo_document(session, issue_id, document_id)
        if existing is None:
            raise IpoNotFoundError(
                f"IPO document {document_id} was not found for issue {issue_id}."
            )
        values = _document_values(data)
        # A digest proves the bytes fetched from one particular remote identity.
        # Reusing it after the URL or document category changes would falsely
        # attribute old bytes to a new source, so reset the cache as one unit.
        if (
            existing.document_url != data.document_url
            or existing.document_type != data.document_type
        ):
            values.update(_empty_document_cache_values(IpoDocumentParseStatus.NOT_DOWNLOADED))
        row = update_ipo_document_values(session, existing, values)
        return _document_record(row)


def delete_document(
    issue_id: int,
    document_id: int,
    *,
    session_factory: SessionFactory = session_scope,
) -> bool:
    """Delete metadata while preserving reviewed proposal provenance."""
    with session_factory() as session:
        if get_ipo_document(session, issue_id, document_id) is None:
            return False
        if (
            get_pending_ipo_extraction_proposal_for_document(session, document_id)
            is not None
        ):
            raise IpoValidationError(
                f"Document {document_id} has a pending extraction proposal."
            )
        return delete_ipo_document_row(session, issue_id, document_id)


def _empty_document_cache_values(
    status: IpoDocumentParseStatus,
) -> dict[str, Any]:
    """Return the all-null provenance tuple required by a non-pending status."""
    return {
        "content_sha256": None,
        "downloaded_at": None,
        "file_path": None,
        "page_count": None,
        "parse_status": status.value,
    }


def _record_document_download_failure(
    *,
    issue_id: int,
    document: IpoDocumentRecord,
    error: IpoDocumentDownloadError,
    audit_recorder: AuditRecorder,
    session_factory: SessionFactory,
) -> None:
    """Emit one secret-safe failure event without weakening database authority.

    Audit storage is useful secondary evidence, but it must never replace the
    already-committed document status or hide the stable downloader exception.
    Consequently an audit sink failure is deliberately swallowed after the
    structured lifecycle event has been emitted.
    """
    metadata: dict[str, Any] = {
        "issue_id": issue_id,
        "document_id": document.id,
        "document_type": document.document_type,
        "error_code": error.code.value,
    }
    log_event(
        logger,
        EVENT_IPO_DOCUMENT_DOWNLOAD_FAILED,
        level=logging.WARNING,
        **metadata,
    )
    try:
        audit_recorder(
            event=EVENT_IPO_DOCUMENT_DOWNLOAD_FAILED,
            metadata=metadata,
            level=logging.WARNING,
            session_factory=session_factory,
        )
    except Exception:  # noqa: BLE001 - the optional audit sink must be best effort.
        return


def _source_changed_error() -> IpoDocumentDownloadError:
    """Return the stable conflict used when source facts change during HTTP."""
    return IpoDocumentDownloadError(IpoDocumentDownloadErrorCode.SOURCE_CHANGED)


def download_document(
    issue_id: int,
    document_id: int,
    *,
    data_dir: Path | None = None,
    downloader: DocumentDownloader = download_document_file,
    audit_recorder: AuditRecorder = record_audit_event,
    session_factory: SessionFactory = session_scope,
) -> IpoDocumentDownloadResult:
    """Download one DRHP/RHP with no database transaction open during HTTP.

    The method intentionally uses two short transactions. The first detaches the
    source row, then closes before potentially slow DNS/HTTP/filesystem work. A
    second transaction records either verified provenance or a failure status.
    The file rename and database commit cannot be one atomic operation; if the
    second commit fails, the immutable hash-named file may remain as a harmless
    orphan for a future cleanup job.
    """
    with session_factory() as session:
        row = get_ipo_document(session, issue_id, document_id)
        if row is None:
            raise IpoNotFoundError(
                f"IPO document {document_id} was not found for issue {issue_id}."
            )
        document = _document_record(row)

    if document.document_type not in {"drhp", "rhp"}:
        raise IpoValidationError("IPO-003 can download only a DRHP or RHP document.")

    cache_root = Path(data_dir) if data_dir is not None else get_settings().data_dir
    try:
        result = downloader(document, data_dir=cache_root)
    except IpoDocumentDownloadError as exc:
        # Failure rows carry no path/hash. This prevents later callers from
        # treating a partial or unverified file as a successful cache entry.
        with session_factory() as session:
            updated = update_ipo_document_cache_if_source_matches(
                session,
                issue_id,
                document_id,
                expected_document_url=document.document_url,
                expected_document_type=document.document_type,
                values=_empty_document_cache_values(
                    IpoDocumentParseStatus.DOWNLOAD_FAILED
                ),
            )
            if not updated and get_ipo_document(session, issue_id, document_id) is None:
                raise IpoNotFoundError(
                    f"IPO document {document_id} disappeared during download."
                ) from exc
        failure = exc if updated else _source_changed_error()
        _record_document_download_failure(
            issue_id=issue_id,
            document=document,
            error=failure,
            audit_recorder=audit_recorder,
            session_factory=session_factory,
        )
        if failure is not exc:
            raise failure from exc
        raise

    with session_factory() as session:
        updated = update_ipo_document_cache_if_source_matches(
            session,
            issue_id,
            document_id,
            expected_document_url=document.document_url,
            expected_document_type=document.document_type,
            values={
                "content_sha256": result.content_sha256,
                "downloaded_at": result.downloaded_at,
                "file_path": result.file_path,
                "page_count": result.page_count,
                "parse_status": result.parse_status.value,
            },
        )
        if not updated and get_ipo_document(session, issue_id, document_id) is None:
            raise IpoNotFoundError(
                f"IPO document {document_id} disappeared during download."
            )
    if not updated:
        failure = _source_changed_error()
        _record_document_download_failure(
            issue_id=issue_id,
            document=document,
            error=failure,
            audit_recorder=audit_recorder,
            session_factory=session_factory,
        )
        raise failure
    log_event(
        logger,
        EVENT_IPO_DOCUMENT_DOWNLOAD_COMPLETED,
        issue_id=issue_id,
        document_id=document_id,
        document_type=document.document_type,
        cache_hit=result.cache_hit,
        bytes_written=result.bytes_written,
    )
    return result


def _manual_email(value: str) -> str:
    """Normalize the authenticated actor email without accepting UI overrides.

    Beginner note:
    This value comes from the signed-in session, never the form. We casefold it so the
    same person is one audit identity regardless of capitalization, and apply only a
    minimal sanity check (non-empty, within the RFC 5321 320-char limit, exactly one
    ``@``) -- full email validation is the auth layer's job, not this adapter's.
    """
    email = str(value).strip().casefold()
    if not email or len(email) > 320 or email.count("@") != 1:
        raise IpoValidationError("entered_by_email must be a valid authenticated email.")
    return email


def _manual_header_values(
    data: IpoManualExtractionData,
    *,
    document: IpoDocumentRecord,
    entered_by_email: str,
    submitted_at: dt.datetime,
) -> dict[str, Any]:
    """Translate one validated form payload into immutable header columns.

    Beginner note:
    Keeping this mapping explicit prevents dataclass fields from being mass-assigned
    into ORM rows. Only reviewed source facts cross the domain/storage boundary.
    """
    return {
        "source_document_id": document.id,
        "source_document_url": document.document_url,
        "source_record_hash": document.record_hash,
        "source_content_sha256": document.content_sha256,
        "financial_amount_unit": data.financial_amount_unit.value,
        "issue_amount_unit": data.issue_amount_unit.value,
        "equity_share_unit": data.equity_share_unit.value,
        "net_worth": data.net_worth,
        "net_worth_page": data.net_worth_page,
        "total_debt": data.total_debt,
        "total_debt_page": data.total_debt_page,
        "cash": data.cash,
        "cash_page": data.cash_page,
        "cash_flow_from_operations": data.cash_flow_from_operations,
        "cash_flow_from_operations_page": data.cash_flow_from_operations_page,
        "equity_shares": data.equity_shares,
        "equity_shares_page": data.equity_shares_page,
        "eps": data.eps,
        "eps_page": data.eps_page,
        "nav_book_value": data.nav_book_value,
        "nav_book_value_page": data.nav_book_value_page,
        "objects_of_issue": data.objects_of_issue,
        "objects_of_issue_page": data.objects_of_issue_page,
        "fresh_issue_amount": data.fresh_issue_amount,
        "fresh_issue_amount_page": data.fresh_issue_amount_page,
        "ofs_amount": data.ofs_amount,
        "ofs_amount_page": data.ofs_amount_page,
        "promoter_holding_pre_issue": data.promoter_holding_pre_issue,
        "promoter_holding_pre_issue_page": data.promoter_holding_pre_issue_page,
        "promoter_holding_post_issue": data.promoter_holding_post_issue,
        "promoter_holding_post_issue_page": data.promoter_holding_post_issue_page,
        "total_assets": data.total_assets,
        "total_assets_page": data.total_assets_page,
        "current_liabilities": data.current_liabilities,
        "current_liabilities_page": data.current_liabilities_page,
        "post_issue_equity_shares": data.post_issue_equity_shares,
        "post_issue_equity_shares_page": data.post_issue_equity_shares_page,
        "entered_by_email": entered_by_email,
        "submitted_at": submitted_at,
    }


def _manual_period_values(data: IpoManualExtractionData) -> list[dict[str, Any]]:
    """Build the exactly three annual child rows in chronological order.

    ``data.periods`` is already sorted oldest-to-newest by the domain contract, so
    numbering them 1..3 with ``enumerate`` records a stable FY1/FY2/FY3 slot.

    Beginner note:
    IPO-005 PBT and finance cost travel with the same period row and their own
    pages; they are raw evidence, never precomputed EBIT or coverage values.
    """
    return [
        {
            "ordinal": ordinal,
            "period_end": period.period_end,
            "revenue": period.revenue,
            "revenue_page": period.revenue_page,
            "ebitda": period.ebitda,
            "ebitda_page": period.ebitda_page,
            "pat": period.pat,
            "pat_page": period.pat_page,
            "profit_before_tax": period.profit_before_tax,
            "profit_before_tax_page": period.profit_before_tax_page,
            "finance_cost": period.finance_cost,
            "finance_cost_page": period.finance_cost_page,
        }
        for ordinal, period in enumerate(data.periods, start=1)
    ]


def _manual_peer_values(data: IpoManualExtractionData) -> list[dict[str, Any]]:
    """Serialize allowlisted peer metrics as exact decimal strings for JSON.

    Beginner note:
    JSON has no decimal type, and storing a ratio as a float would reintroduce the
    binary rounding the domain worked to avoid. ``format(value, "f")`` writes the exact
    decimal as text (e.g. ``"21.4000"``); the detached record parses it straight back
    into ``Decimal`` on read.
    """
    return [
        {
            "company_name": peer.company_name,
            "company_key": peer.company_key,
            "source_page": peer.source_page,
            "metrics_json": {
                IpoPeerMetric(metric).value: format(value, "f")
                for metric, value in peer.metrics.items()
            },
        }
        for peer in data.peers
    ]


def _manual_record(row: Any) -> IpoManualExtractionRecord:
    """Detach an ORM revision and restore enums, decimals, periods, and peers.

    Beginner note:
    The returned frozen object is safe after the session closes. Nullable IPO-005
    fields are retained as ``None`` for legacy revisions rather than coerced to zero.
    """
    periods = tuple(
        IpoManualPeriodData(
            period_end=period.period_end,
            revenue=period.revenue,
            revenue_page=period.revenue_page,
            ebitda=period.ebitda,
            ebitda_page=period.ebitda_page,
            pat=period.pat,
            pat_page=period.pat_page,
            profit_before_tax=period.profit_before_tax,
            profit_before_tax_page=period.profit_before_tax_page,
            finance_cost=period.finance_cost,
            finance_cost_page=period.finance_cost_page,
        )
        for period in sorted(row.periods, key=lambda value: value.ordinal)
    )
    peers = tuple(
        IpoPeerValuationData(
            company_name=peer.company_name,
            source_page=peer.source_page,
            metrics={
                IpoPeerMetric(metric): value
                for metric, value in peer.metrics_json.items()
            },
        )
        for peer in sorted(row.peers, key=lambda value: (value.company_key, value.id))
    )
    return IpoManualExtractionRecord(
        id=row.id,
        issue_id=row.issue_id,
        source_document_id=row.source_document_id,
        source_document_url=row.source_document_url,
        source_record_hash=row.source_record_hash,
        source_content_sha256=row.source_content_sha256,
        financial_amount_unit=IpoAmountUnit(row.financial_amount_unit),
        issue_amount_unit=IpoAmountUnit(row.issue_amount_unit),
        equity_share_unit=IpoShareUnit(row.equity_share_unit),
        periods=periods,
        net_worth=row.net_worth,
        net_worth_page=row.net_worth_page,
        total_debt=row.total_debt,
        total_debt_page=row.total_debt_page,
        cash=row.cash,
        cash_page=row.cash_page,
        cash_flow_from_operations=row.cash_flow_from_operations,
        cash_flow_from_operations_page=row.cash_flow_from_operations_page,
        equity_shares=row.equity_shares,
        equity_shares_page=row.equity_shares_page,
        eps=row.eps,
        eps_page=row.eps_page,
        nav_book_value=row.nav_book_value,
        nav_book_value_page=row.nav_book_value_page,
        objects_of_issue=row.objects_of_issue,
        objects_of_issue_page=row.objects_of_issue_page,
        fresh_issue_amount=row.fresh_issue_amount,
        fresh_issue_amount_page=row.fresh_issue_amount_page,
        ofs_amount=row.ofs_amount,
        ofs_amount_page=row.ofs_amount_page,
        promoter_holding_pre_issue=row.promoter_holding_pre_issue,
        promoter_holding_pre_issue_page=row.promoter_holding_pre_issue_page,
        promoter_holding_post_issue=row.promoter_holding_post_issue,
        promoter_holding_post_issue_page=row.promoter_holding_post_issue_page,
        peers=peers,
        entered_by_email=row.entered_by_email,
        submitted_at=_utc(row.submitted_at),
        total_assets=row.total_assets,
        total_assets_page=row.total_assets_page,
        current_liabilities=row.current_liabilities,
        current_liabilities_page=row.current_liabilities_page,
        post_issue_equity_shares=row.post_issue_equity_shares,
        post_issue_equity_shares_page=row.post_issue_equity_shares_page,
    )


def load_manual_edit_context(
    issue_id: int, document_id: int, *, session_factory: SessionFactory = session_scope,
) -> IpoManualEditContext:
    """Capture a coherent source and manual baseline before slow editing/work.

    Args:
        issue_id: Owning IPO issue.
        document_id: Selected registered source.
        session_factory: Short caller-visible transaction boundary.

    Returns:
        Detached issue, document, latest profile and manual-only generation.

    Raises:
        IpoNotFoundError: If the issue or owned source is absent.
        IpoValidationError: If required state is missing.
        IpoProposalConflictError: If evidence kept changing across three attempts.

    Beginner note:
        This runs on every rerun of the admin pages, so it takes no write lock
        (a lock here meant a database-wide write lock on SQLite per render).
        Coherence comes from ordering instead: read the manual generation and
        scoring revision FIRST, then every component, then both scalars again.
        A revision committed in between changes the scalars, so the attempt is
        discarded; reading the generation first is what makes "old generation
        paired with a newer profile" impossible. Saves and approvals still lock
        and recheck the generation and source before writing anything.
    """
    for attempt in range(3):
        pause_before_retry(attempt)
        with session_factory() as session:
            before = (get_ipo_manual_revision(session, issue_id), get_ipo_scoring_state_values(session, issue_id))
            issue = get_ipo_issue(session, issue_id)
            if issue is None:
                raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
            if before[0] is None or before[1] is None:
                raise IpoValidationError("IPO issue is missing its required manual baseline state.")
            document = get_ipo_document(session, issue_id, document_id)
            if document is None:
                raise IpoNotFoundError(f"Document {document_id} was not found for IPO issue {issue_id}.")
            profile = get_latest_ipo_manual_extraction(session, issue_id)
            context = IpoManualEditContext(
                issue=_issue_record(issue), document=_document_record(document), manual_revision=before[0],
                latest_profile=_manual_record(profile) if profile is not None else None,
            )
            after = (get_ipo_manual_revision(session, issue_id), get_ipo_scoring_state_values(session, issue_id))
        if after == before:
            return context
    raise IpoProposalConflictError(
        "edit_context_changed", "The evidence changed repeatedly while loading. Reload the page and try again."
    )


def _check_manual_baseline(expected: int | None, current: int | None) -> None:
    """Fail closed on unknown or superseded manual authority.

    Args:
        expected: Original host-captured generation; None means never captured.
        current: Fresh storage scalar read under the issue state lock.

    Returns:
        None if both generations are known and identical.

    Raises:
        IpoProposalConflictError: For an unknown baseline, missing state
            (``missing_manual_state``) or a changed generation.

    Beginner note:
        NULL means extraction never captured an authority baseline; zero is a
        trusted observation of empty history. Neither human review nor HIGH
        confidence grants permission to overwrite a later correction. Missing
        state gets its own code: "newer evidence exists" would send the admin
        to reload for a revision that does not exist.
    """
    if expected is None:
        raise IpoProposalConflictError(
            "unknown_manual_baseline",
            "This proposal has no trusted manual baseline. Reject it and re-run extraction, "
            "or re-enter the evidence manually.",
        )
    if current is None:
        raise IpoProposalConflictError(
            "missing_manual_state",
            "This IPO issue is missing its manual-revision state, so evidence cannot be saved safely. "
            "Ask an administrator to check the issue's scoring state.",
        )
    if expected != current:
        raise IpoProposalConflictError(
            "manual_revision_changed",
            "Newer manual evidence exists. Reload and review before entering a fresh revision.",
        )


def submit_manual_extraction(
    issue_id: int,
    data: IpoManualExtractionData,
    *,
    entered_by_email: str,
    data_dir: Path | None = None,
    expected_context: IpoManualEditContext | None = None,
    verify_copied_citations: bool = False,
    now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    audit_recorder: AuditRecorder = record_audit_event,
    session_factory: SessionFactory = session_scope,
) -> IpoManualExtractionRecord:
    """Verify a source-bound draft, then atomically append a complete revision.

    Args:
        issue_id: Issue that owns the selected prospectus.
        data: Validated reported values, units, periods, peers and source pages.
        entered_by_email: Authenticated caller identity, never a payload author.
        data_dir: Verified cache root override, primarily for disposable tests.
        expected_context: Retained context from when editing began. Browser forms
            must supply it. Omitted programmatic contexts are captured at entry
            and protect only this call's file-verification window, not prior edits.
        verify_copied_citations: Require deterministic matching against the selected
            PDF for every fact copied from previous evidence; no AI is called.
        now: Aware timestamp supplier for the immutable receipt.
        audit_recorder: Best-effort audit sink invoked after commit.
        session_factory: Caller-visible transaction scopes.

    Returns:
        Complete detached immutable revision with its periods and peers.

    Raises:
        IpoNotFoundError: If the issue or selected source is absent.
        IpoProposalConflictError: If newer manual evidence supersedes the draft.
        IpoValidationError: For invalid actor/time, changed source, bad cache or
            copied citations that do not match the selected PDF.

    Beginner note:
        Capture and final checks use short state-first transactions. Hashing and
        bounded PDF parsing run outside those scopes. The final baseline/source
        check and all child inserts share a lock and transaction, so a concurrent
        correction cannot slip between validation and commit. The revision token
        advances even for a backdated receipt; chronological display order stays
        unchanged. A failed write restores both manual and scoring generations.
    """
    actor = _manual_email(entered_by_email)
    submitted_at = now()
    if not isinstance(submitted_at, dt.datetime) or submitted_at.tzinfo is None:
        raise IpoValidationError("The manual-extraction clock must return a timezone-aware datetime.")
    submitted_at = submitted_at.astimezone(dt.UTC)

    # Legacy programmatic callers capture only their own verification window.
    # Browser forms MUST pass their retained context from when editing began.
    context = expected_context or load_manual_edit_context(
        issue_id, data.source_document_id, session_factory=session_factory,
    )
    if context.issue.id != issue_id or context.document.id != data.source_document_id:
        raise IpoValidationError("The manual draft does not belong to this issue and source.")
    observed = load_manual_edit_context(issue_id, data.source_document_id, session_factory=session_factory)
    if not same_source(context.document, observed.document):
        raise IpoValidationError("The selected IPO source document changed before submission.")
    _check_manual_baseline(context.manual_revision, observed.manual_revision)
    document = context.document

    if document.document_type not in {"drhp", "rhp"}:
        raise IpoValidationError("Manual extraction accepts only a cached DRHP or RHP document.")
    cache_root = Path(data_dir) if data_dir is not None else get_settings().data_dir
    try:
        verified = verify_cached_document_file(document, data_dir=cache_root)
    except IpoDocumentDownloadError as exc:
        raise IpoValidationError("Manual extraction requires a verified cached PDF.") from exc

    if verify_copied_citations:
        from backend.ipo.agents.financial_extractor import verify_manual_copy_citations

        verify_manual_copy_citations(data, cache_root=cache_root, file_path=verified.file_path)

    with session_factory() as session:
        if not lock_ipo_scoring_state(session, issue_id):
            raise IpoValidationError("IPO issue is missing its required manual baseline state.")
        _check_manual_baseline(context.manual_revision, get_ipo_manual_revision(session, issue_id))
        current = get_ipo_document(session, issue_id, data.source_document_id)
        if current is None:
            raise IpoValidationError("The selected IPO source document changed before submission.")
        if (
            not same_source(document, _document_record(current))
            or current.document_type != document.document_type
            or current.document_url != document.document_url
            or current.content_sha256 != verified.content_sha256
            or current.file_path != verified.file_path
        ):
            raise IpoValidationError("The selected IPO source document changed before submission.")
        inserted = insert_ipo_manual_extraction(
            session,
            issue_id,
            _manual_header_values(
                data,
                document=document,
                entered_by_email=actor,
                submitted_at=submitted_at,
            ),
            _manual_period_values(data),
            _manual_peer_values(data),
        )
        record = _manual_record(inserted)

    metadata = {
        "issue_id": issue_id,
        "extraction_id": record.id,
        "document_id": data.source_document_id,
        "period_count": len(record.periods),
        "peer_count": len(record.peers),
    }
    log_event(
        logger,
        EVENT_IPO_MANUAL_EXTRACTION_SUBMITTED,
        issue_id=issue_id,
        extraction_id=record.id,
        document_id=data.source_document_id,
        period_count=len(record.periods),
        peer_count=len(record.peers),
    )
    # The committed extraction row is authoritative. Audit storage is useful
    # secondary evidence, but its outage must not make the UI report that the
    # already-successful submission failed.
    with suppress(Exception):
        audit_recorder(
            event=EVENT_IPO_MANUAL_EXTRACTION_SUBMITTED,
            user_email=actor,
            metadata=metadata,
            session_factory=session_factory,
        )
    return record


def get_manual_extraction(
    issue_id: int,
    extraction_id: int,
    *,
    session_factory: SessionFactory = session_scope,
) -> IpoManualExtractionRecord | None:
    """Return one detached immutable revision scoped to its owning issue."""
    with session_factory() as session:
        row = get_ipo_manual_extraction(session, issue_id, extraction_id)
        return _manual_record(row) if row is not None else None


def list_manual_extractions(
    issue_id: int,
    *,
    session_factory: SessionFactory = session_scope,
) -> list[IpoManualExtractionRecord]:
    """List a known issue's revisions newest-first without exposing ORM rows."""
    with session_factory() as session:
        if get_ipo_issue(session, issue_id) is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        return [
            _manual_record(row)
            for row in list_ipo_manual_extraction_rows(session, issue_id)
        ]


def get_latest_manual_profile(
    issue_id: int,
    *,
    session_factory: SessionFactory = session_scope,
) -> IpoManualExtractionRecord | None:
    """Return the latest canonical raw-data profile without deriving scores."""
    with session_factory() as session:
        if get_ipo_issue(session, issue_id) is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        row = get_latest_ipo_manual_extraction(session, issue_id)
        return _manual_record(row) if row is not None else None


def get_latest_ipo_ratios(
    issue_id: int,
    *,
    session_factory: SessionFactory = session_scope,
) -> IpoRatioAnalysis | None:
    """Calculate ratios from one consistent issue/latest-revision snapshot.

    Beginner note:
    Both rows are detached inside the same short read transaction, then the pure
    engine runs after the session closes. The database therefore stores source
    evidence only, while this repeatable read model cannot hold locks during math.
    """
    with session_factory() as session:
        issue_row = get_ipo_issue(session, issue_id)
        if issue_row is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        profile_row = get_latest_ipo_manual_extraction(session, issue_id)
        issue = _issue_record(issue_row)
        profile = _manual_record(profile_row) if profile_row is not None else None
    if profile is None:
        return None
    return calculate_ipo_ratios(
        profile,
        price_band_high=issue.price_band_high,
        issue_updated_at=issue.updated_at,
    )


def load_ipo_scoring_snapshot(
    issue_id: int,
    *,
    as_of: dt.datetime,
    session_factory: SessionFactory = session_scope,
) -> IpoScoringSnapshot:
    """Detach one revision-consistent evidence and current-selection bundle.

    Args:
        issue_id: Issue whose evidence and selected history are required.
        as_of: Aware business clock, normalized to UTC before time-derived rules.
        session_factory: Fresh caller-owned read transaction for this attempt.

    Returns:
        Detached inputs, scalar state and a complete issue-owned historical pair.

    Raises:
        IpoNotFoundError: If the issue does not exist.
        IpoScoringConflictError: If committed writes changed the bundle.
        IpoValidationError: If the issue has no scoring state row (not retryable).
        ValueError: If the injected clock is naive.

    Beginner note:
        One READ COMMITTED transaction alone is not a consistent snapshot.
        Compare scalar state SQL reads around all input and eager-child reads;
        ORM identity-map values cannot provide the second read. This function
        does exactly one attempt so the service owns one three-attempt budget.
    """
    from backend.ipo.scoring.factor_derivation import (
        IpoFactorInputs,
        derive_debt_reduction_purpose_evidence,
    )

    as_of = normalize_scoring_time(as_of)
    with session_factory() as session:
        before = get_ipo_scoring_state_values(session, issue_id)
        issue_row = get_ipo_issue(session, issue_id)
        if issue_row is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        if before is None:
            # A permanent integrity gap, not a race: a retry can never succeed.
            raise IpoValidationError("IPO scoring state is missing.")
        profile_row = get_latest_ipo_manual_extraction(session, issue_id)
        subscription_row = get_latest_ipo_subscription(session, issue_id)
        enrichment_rows = list_ipo_enrichment_signal_rows(session, issue_id)
        document_rows = list_ipo_document_rows(session, issue_id)
        issue = _issue_record(issue_row)
        profile = _manual_record(profile_row) if profile_row is not None else None
        subscription = (
            _subscription_record(subscription_row)
            if subscription_row is not None
            else None
        )
        enrichment = tuple(
            _enrichment_signal_record(row) for row in enrichment_rows
        )
        source_documents = tuple(
            dict.fromkeys(
                row.document_url
                for row in document_rows
                if row.document_type in {"drhp", "rhp"}
            )
        )
        selected = (
            get_ipo_evaluation_rows(session, issue_id, before[1])
            if before[1] is not None else get_latest_ipo_evaluation_rows(session, issue_id)
        )
        evaluation = _evaluation_record(*selected) if selected is not None else None
        after = get_ipo_scoring_state_values(session, issue_id)
        if before != after:
            raise IpoScoringConflictError("IPO inputs changed during snapshot assembly.")
    ratios = (
        calculate_ipo_ratios(
            profile,
            price_band_high=issue.price_band_high,
            issue_updated_at=issue.updated_at,
        )
        if profile is not None
        else None
    )
    inputs = IpoFactorInputs(
        issue=issue,
        profile=profile,
        ratios=ratios,
        subscription=subscription,
        as_of=as_of,
        enrichment=enrichment,
        debt_reduction_purpose=derive_debt_reduction_purpose_evidence(profile),
        source_documents=source_documents,
    )

    return IpoScoringSnapshot(inputs, IpoScoringStateRecord(*before), evaluation)


def load_ipo_factor_inputs_snapshot(
    issue_id: int, *, as_of: dt.datetime, session_factory: SessionFactory = session_scope
) -> IpoFactorInputs:
    """Keep the historical input-only API with revision-validated assembly.

    Args:
        issue_id: Issue whose complete scoring inputs should be detached.
        as_of: Aware business clock, normalized to UTC for eligibility rules.
        session_factory: Caller-owned read transaction factory for this attempt.

    Returns:
        Detached input bundle whose scalar revision was unchanged around all
        component and eager-child reads; selection metadata is not returned.

    Raises:
        IpoNotFoundError: If the issue does not exist or disappears during assembly.
        IpoScoringConflictError: If the state changes during this single attempt;
            callers may reload later without assuming success.
        IpoValidationError: If the issue has no scoring state row (not retryable).
        ValueError: If as_of has no timezone offset.

    Beginner note:
        Conflicts propagate to the caller; this compatibility wrapper introduces
        no nested retry budget and never writes verification state. Unlike the
        current-evaluation reader's three-attempt policy, this loader makes one
        attempt so orchestration can share its budget with publication conflicts.
    """
    return load_ipo_scoring_snapshot(issue_id, as_of=as_of, session_factory=session_factory).inputs


def list_scoring_states(
    *, session_factory: SessionFactory = session_scope
) -> dict[int, IpoScoringStateRecord]:
    """Return every issue's detached scoring state from one cheap read.

    Args:
        session_factory: Caller-owned read transaction factory.

    Returns:
        Mapping of issue ID to its scalar revision/selection/verification state.

    Beginner note:
        This is the dashboard's cache key. It deliberately reads no evidence:
        comparing these small tuples tells the caller which issues' detached
        evidence snapshots are still current without reassembling them.
    """
    with session_factory() as session:
        return {
            issue_id: IpoScoringStateRecord(*values)
            for issue_id, values in list_ipo_scoring_state_values(session).items()
        }


_STATUS_ORDER = {
    IpoStatus.DRHP_FILED: 0,
    IpoStatus.RHP_FILED: 1,
    IpoStatus.OPEN: 2,
    IpoStatus.CLOSED: 3,
    IpoStatus.LISTED: 4,
}


def _ingestion_issue_values(data: IpoFilingData) -> dict[str, Any]:
    """Build authoritative issue columns from one normalized official filing."""
    return {
        "company_name": data.company_name,
        "sebi_company_key": data.sebi_company_key,
        "issue_type": data.issue_type.value,
        "status": data.status.value,
        "source_url": data.source_url,
        "source_confidence": Confidence.HIGH.value,
    }


def _ingestion_document_values(data: IpoFilingData) -> dict[str, Any]:
    """Build metadata-only document columns; IPO-002 never supplies PDF bytes."""
    return {
        "document_type": data.document_type,
        "document_url": data.document_url,
        "source_url": data.source_url,
        "source_confidence": Confidence.HIGH.value,
        "filing_date": data.filing_date,
        "record_hash": data.record_hash,
    }


def _changed_values(row: Any, desired: dict[str, Any]) -> dict[str, Any]:
    """Return only differing columns so an idempotent scan performs no update."""
    return {name: value for name, value in desired.items() if getattr(row, name) != value}


def ingest_filings(
    filings: tuple[IpoFilingData, ...] | list[IpoFilingData],
    *,
    session_factory: SessionFactory = session_scope,
) -> IpoIngestionSummary:
    """Atomically create/update issues and documents for one fetched category.

    Beginner note:
    The caller opens one invocation per SEBI category. If any ownership conflict
    appears, the session context rolls the whole category back while other
    categories handled by the job remain independently committed.
    """
    counts = {
        "received": len(filings),
        "issues_created": 0,
        "issues_updated": 0,
        "documents_created": 0,
        "documents_updated": 0,
        "unchanged": 0,
    }
    with session_factory() as session:
        for filing in filings:
            issue = get_ipo_issue_by_sebi_key(session, filing.sebi_company_key)
            issue_changed = False
            if issue is None:
                legacy_matches = list_unclaimed_ipo_issues_by_company_name(
                    session, filing.company_name
                )
                if len(legacy_matches) == 1:
                    issue = legacy_matches[0]
                    update_ipo_issue_row(
                        session,
                        issue.id,
                        {"sebi_company_key": filing.sebi_company_key},
                    )
                    issue_changed = True
                    counts["issues_updated"] += 1
                else:
                    issue = insert_ipo_issue(session, _ingestion_issue_values(filing))
                    counts["issues_created"] += 1

            desired_issue: dict[str, Any] = {}
            current_status = IpoStatus(issue.status)
            if issue.source_confidence != Confidence.HIGH.value:
                desired_issue["source_confidence"] = Confidence.HIGH.value
            if issue.source_url is None:
                desired_issue["source_url"] = filing.source_url
            if _STATUS_ORDER[filing.status] > _STATUS_ORDER[current_status]:
                desired_issue.update(
                    status=filing.status.value,
                    source_url=filing.source_url,
                    source_confidence=Confidence.HIGH.value,
                )
            if issue.issue_type == IpoIssueType.UNKNOWN.value and filing.issue_type is IpoIssueType.SME:
                desired_issue["issue_type"] = IpoIssueType.SME.value
            changes = _changed_values(issue, desired_issue)
            if changes:
                update_ipo_issue_row(session, issue.id, changes)
                if not issue_changed:
                    counts["issues_updated"] += 1
                issue_changed = True

            document = get_ipo_document_by_record_hash(session, filing.record_hash)
            if document is None:
                document = get_ipo_document_by_url(session, filing.document_url)
            if document is not None and document.issue_id != issue.id:
                raise IpoValidationError(
                    "SEBI filing fingerprint or URL is owned by another IPO issue."
                )

            document_values = _ingestion_document_values(filing)
            if document is None:
                insert_ipo_document(session, issue.id, document_values)
                counts["documents_created"] += 1
            else:
                document_changes = _changed_values(document, document_values)
                if document_changes:
                    update_ipo_document_values(session, document, document_changes)
                    counts["documents_updated"] += 1
                elif not issue_changed:
                    counts["unchanged"] += 1

    return IpoIngestionSummary(**counts)


def get_latest_filing_date(
    *, session_factory: SessionFactory = session_scope
) -> dt.date | None:
    """Return the newest filing date used as the next scan's overlap watermark.

    ``None`` means the database has no inventoried filings, so the job uses its
    documented 30-day bootstrap window instead.
    """
    with session_factory() as session:
        return get_latest_ipo_filing_date(session)


def _financial_values(data: IpoFinancialData) -> dict[str, Any]:
    """Normalize flexible period metrics into secret-safe JSON column values."""
    normalized = normalize_secret_safe_json(dict(data.metrics))
    if not isinstance(normalized, dict):
        raise IpoValidationError("Normalized financial metrics must remain an object.")
    return {
        "period_end": data.period_end,
        "period_type": data.period_type.value,
        "metrics_json": normalized,
        "source_document_id": data.source_document_id,
        "source_url": data.source_url,
        "source_confidence": data.source_confidence.value,
    }


def _financial_record(row: Any) -> IpoFinancialRecord:
    """Detach one financial ORM row and restore its typed period metadata."""
    return IpoFinancialRecord(
        id=row.id,
        issue_id=row.issue_id,
        period_end=row.period_end,
        period_type=FinancialPeriodType(row.period_type),
        metrics=row.metrics_json,
        source_document_id=row.source_document_id,
        source_url=row.source_url,
        source_confidence=Confidence(row.source_confidence),
        created_at=_utc(row.created_at),
        updated_at=_utc(row.updated_at),
    )


def _validate_source_document(session: Any, issue_id: int, source_document_id: int | None) -> None:
    """Reject financial provenance that points outside its parent IPO issue.

    ``None`` is valid for legacy/manual facts. A supplied id must resolve under
    the same issue, preventing another company's prospectus from being credited
    as the source of these financial metrics.
    """
    if source_document_id is None:
        return
    if get_ipo_document(session, issue_id, source_document_id) is None:
        raise IpoValidationError(
            f"Source document {source_document_id} does not belong to IPO issue {issue_id}."
        )


def create_financial(
    issue_id: int,
    data: IpoFinancialData,
    *,
    session_factory: SessionFactory = session_scope,
) -> IpoFinancialRecord:
    """Create one period after validating its issue and optional source owner."""
    with session_factory() as session:
        if get_ipo_issue(session, issue_id) is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        _validate_source_document(session, issue_id, data.source_document_id)
        return _financial_record(insert_ipo_financial(session, issue_id, _financial_values(data)))


def get_financial(
    issue_id: int,
    financial_id: int,
    *,
    session_factory: SessionFactory = session_scope,
) -> IpoFinancialRecord | None:
    """Return a detached financial period scoped to its parent issue."""
    with session_factory() as session:
        row = get_ipo_financial(session, issue_id, financial_id)
        return _financial_record(row) if row is not None else None


def list_financials(
    issue_id: int, *, session_factory: SessionFactory = session_scope
) -> list[IpoFinancialRecord]:
    """List newest financial periods first for a known parent issue."""
    with session_factory() as session:
        if get_ipo_issue(session, issue_id) is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        return [_financial_record(row) for row in list_ipo_financial_rows(session, issue_id)]


def update_financial(
    issue_id: int,
    financial_id: int,
    data: IpoFinancialData,
    *,
    session_factory: SessionFactory = session_scope,
) -> IpoFinancialRecord:
    """Replace one period's mutable facts after rechecking provenance ownership."""
    with session_factory() as session:
        _validate_source_document(session, issue_id, data.source_document_id)
        row = update_ipo_financial_row(
            session, issue_id, financial_id, _financial_values(data)
        )
        if row is None:
            raise IpoNotFoundError(
                f"IPO financial {financial_id} was not found for issue {issue_id}."
            )
        return _financial_record(row)


def delete_financial(
    issue_id: int,
    financial_id: int,
    *,
    session_factory: SessionFactory = session_scope,
) -> bool:
    """Delete an issue-owned financial period, returning false when absent."""
    with session_factory() as session:
        return delete_ipo_financial_row(session, issue_id, financial_id)


def _subscription_values(data: IpoSubscriptionData) -> dict[str, Any]:
    """Translate one validated demand snapshot into primitive column values."""
    return {
        "captured_at": data.captured_at,
        "qib_multiple": data.qib_multiple,
        "nii_multiple": data.nii_multiple,
        "retail_multiple": data.retail_multiple,
        "total_multiple": data.total_multiple,
        "source_url": data.source_url,
        "source_confidence": data.source_confidence.value,
    }


def _subscription_record(row: Any) -> IpoSubscriptionRecord:
    """Detach a subscription row and normalize its capture timestamp to UTC."""
    return IpoSubscriptionRecord(
        id=row.id,
        issue_id=row.issue_id,
        captured_at=_utc(row.captured_at),
        qib_multiple=row.qib_multiple,
        nii_multiple=row.nii_multiple,
        retail_multiple=row.retail_multiple,
        total_multiple=row.total_multiple,
        source_url=row.source_url,
        source_confidence=Confidence(row.source_confidence),
        created_at=_utc(row.created_at),
    )


def create_subscription(
    issue_id: int,
    data: IpoSubscriptionData,
    *,
    session_factory: SessionFactory = session_scope,
) -> IpoSubscriptionRecord:
    """Append one timestamped subscription snapshot to an existing issue."""
    with session_factory() as session:
        if get_ipo_issue(session, issue_id) is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        return _subscription_record(
            insert_ipo_subscription(session, issue_id, _subscription_values(data))
        )


def get_subscription(
    issue_id: int,
    subscription_id: int,
    *,
    session_factory: SessionFactory = session_scope,
) -> IpoSubscriptionRecord | None:
    """Return a detached subscription snapshot scoped to its issue."""
    with session_factory() as session:
        row = get_ipo_subscription(session, issue_id, subscription_id)
        return _subscription_record(row) if row is not None else None


def list_subscriptions(
    issue_id: int, *, session_factory: SessionFactory = session_scope
) -> list[IpoSubscriptionRecord]:
    """List demand snapshots newest-first so callers see current demand first."""
    with session_factory() as session:
        if get_ipo_issue(session, issue_id) is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        return [
            _subscription_record(row)
            for row in list_ipo_subscription_rows(session, issue_id)
        ]


def update_subscription(
    issue_id: int,
    subscription_id: int,
    data: IpoSubscriptionData,
    *,
    session_factory: SessionFactory = session_scope,
) -> IpoSubscriptionRecord:
    """Replace one issue-owned demand snapshot or raise typed not-found."""
    with session_factory() as session:
        row = update_ipo_subscription_row(
            session, issue_id, subscription_id, _subscription_values(data)
        )
        if row is None:
            raise IpoNotFoundError(
                f"IPO subscription {subscription_id} was not found for issue {issue_id}."
            )
        return _subscription_record(row)


def delete_subscription(
    issue_id: int,
    subscription_id: int,
    *,
    session_factory: SessionFactory = session_scope,
) -> bool:
    """Delete one issue-owned snapshot and remain idempotent when absent."""
    with session_factory() as session:
        return delete_ipo_subscription_row(session, issue_id, subscription_id)


def _enrichment_signal_record(row: Any) -> IpoEnrichmentSignalRecord:
    """Reassemble one enrichment ORM row into a detached typed record.

    Beginner note:
        The storage layer returns a mutable SQLAlchemy row. Converting it at the
        repository boundary normalizes timestamps and authority enums, then the
        domain dataclass freezes the nested payload for safe use elsewhere.
    """
    return IpoEnrichmentSignalRecord(
        id=row.id,
        issue_id=row.issue_id,
        signal_type=IpoEnrichmentSignalType(row.signal_type),
        captured_at=_utc(row.captured_at),
        query_text=row.query_text,
        payload=tuple(dict(entry) for entry in row.payload_json),
        parsed_value=row.parsed_value,
        quarantined=bool(row.quarantined),
        confidence=Confidence(row.confidence),
        source_policy=row.source_policy,
        created_at=_utc(row.created_at),
        authority=IpoEvidenceAuthority(row.authority_level),
        corroborated=bool(row.corroborated),
        authority_policy_version=row.authority_policy_version,
        batch_usability=IpoEnrichmentBatchUsability(row.batch_usability),
        semantic_hash=row.semantic_hash,
        first_seen_at=_utc(row.first_seen_at),
        last_seen_at=_utc(row.last_seen_at),
    )


def _enrichment_semantic_hash(signal: IpoEnrichmentSignalData) -> str:
    """Hash stable advisory evidence while excluding observation timestamps.

    Beginner note:
        Seeing the same search result tomorrow should refresh its
        ``last_seen_at`` value, not create another vote in scoring. The hash
        therefore includes semantic content and policy but excludes volatile
        capture time.
    """
    payload = {
        "signal_type": signal.signal_type.value,
        "query_text": signal.query_text,
        "payload": normalize_secret_safe_json(
            [dict(entry) for entry in signal.payload]
        ),
        "parsed_value": (
            str(signal.parsed_value) if signal.parsed_value is not None else None
        ),
        "quarantined": signal.quarantined,
        "confidence": signal.confidence.value,
        "source_policy": signal.source_policy,
        "authority": signal.authority.value,
        "corroborated": signal.corroborated,
        "authority_policy_version": signal.authority_policy_version,
        "batch_usability": signal.batch_usability.value,
    }
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def record_enrichment_signals(
    issue_id: int,
    signals: list[IpoEnrichmentSignalData],
    *,
    session_factory: SessionFactory = session_scope,
) -> list[IpoEnrichmentSignalRecord]:
    """Persist one already-quarantined enrichment batch for a known issue.

    Beginner note:
        The collector validates and quarantine-scans everything before this
        function runs, so persistence is a plain typed hand-off: verify the
        parent issue exists, stage the batch in one transaction, and return
        detached records. Payloads still pass through the secret-safe JSON
        normalizer as a last line of defense for every stored sink.
    """
    with session_factory() as session:
        if get_ipo_issue(session, issue_id) is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        rows = []
        for signal in signals:
            semantic_hash = signal.semantic_hash or _enrichment_semantic_hash(signal)
            values = {
                "signal_type": signal.signal_type.value,
                "captured_at": signal.captured_at,
                "query_text": signal.query_text,
                "payload_json": normalize_secret_safe_json(
                    [dict(entry) for entry in signal.payload]
                ),
                "parsed_value": signal.parsed_value,
                "quarantined": signal.quarantined,
                "confidence": signal.confidence.value,
                "source_policy": signal.source_policy,
                "authority_level": signal.authority.value,
                "corroborated": signal.corroborated,
                "authority_policy_version": signal.authority_policy_version,
                "batch_usability": signal.batch_usability.value,
                "semantic_hash": semantic_hash,
                "first_seen_at": signal.captured_at,
                "last_seen_at": signal.captured_at,
            }
            rows.append(upsert_ipo_enrichment_signal(session, issue_id, values))
        return [_enrichment_signal_record(row) for row in rows]


def list_enrichment_signals(
    issue_id: int,
    *,
    signal_type: IpoEnrichmentSignalType | None = None,
    since: dt.datetime | None = None,
    session_factory: SessionFactory = session_scope,
) -> list[IpoEnrichmentSignalRecord]:
    """List one issue's enrichment signals newest-first with optional filters.

    ``since`` bounds staleness in SQL (the GMP factor only trusts recent
    observations) instead of loading dead history into memory.

    Beginner note:
        Callers receive both usable and quarantined records because the latter
        are part of the audit trail. The central authority policy decides what
        may influence scoring; list operations do not silently erase evidence.
    """
    with session_factory() as session:
        if get_ipo_issue(session, issue_id) is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        rows = list_ipo_enrichment_signal_rows(
            session,
            issue_id,
            signal_type=signal_type.value if signal_type is not None else None,
            since=since,
        )
        return [_enrichment_signal_record(row) for row in rows]


# Singleton value fields shared by the proposal payload and the manual data
# contract. Every name below appears in the payload with a paired
# ``<name>_page`` citation, exactly like a hand-entered submission.
_PROPOSAL_VALUE_FIELDS = (
    "net_worth",
    "total_debt",
    "cash",
    "cash_flow_from_operations",
    "equity_shares",
    "eps",
    "nav_book_value",
    "fresh_issue_amount",
    "ofs_amount",
    "promoter_holding_pre_issue",
    "promoter_holding_post_issue",
    "total_assets",
    "current_liabilities",
    "post_issue_equity_shares",
)


def _proposal_payload_to_manual_data(
    payload: Mapping[str, Any], source_document_id: int
) -> IpoManualExtractionData:
    """Reconstruct the strict manual-extraction contract from a proposal payload.

    Beginner note:
        This is the fail-closed heart of the review flow. The payload is data
        under review, so nothing in it is trusted: every value is re-parsed
        into ``Decimal``/``date`` and the resulting ``IpoManualExtractionData``
        runs the exact ``__post_init__`` validation a hand-entered submission
        runs. A corrupted or tampered payload therefore raises here and can
        never become an immutable revision.
    """
    try:
        periods = tuple(
            IpoManualPeriodData(
                period_end=dt.date.fromisoformat(str(entry["period_end"])),
                revenue=Decimal(str(entry["revenue"])),
                revenue_page=int(entry["revenue_page"]),
                ebitda=Decimal(str(entry["ebitda"])),
                ebitda_page=int(entry["ebitda_page"]),
                pat=Decimal(str(entry["pat"])),
                pat_page=int(entry["pat_page"]),
                profit_before_tax=Decimal(str(entry["profit_before_tax"])),
                profit_before_tax_page=int(entry["profit_before_tax_page"]),
                finance_cost=Decimal(str(entry["finance_cost"])),
                finance_cost_page=int(entry["finance_cost_page"]),
            )
            for entry in payload["periods"]
        )
        peers = tuple(
            IpoPeerValuationData(
                company_name=str(entry["company_name"]),
                source_page=int(entry["source_page"]),
                metrics={
                    str(metric): Decimal(str(value))
                    for metric, value in dict(entry["metrics"]).items()
                },
            )
            for entry in payload["peers"]
        )
        values: dict[str, Any] = {}
        for name in _PROPOSAL_VALUE_FIELDS:
            values[name] = Decimal(str(payload[name]))
            values[f"{name}_page"] = int(payload[f"{name}_page"])
        return IpoManualExtractionData(
            source_document_id=source_document_id,
            financial_amount_unit=IpoAmountUnit(str(payload["financial_amount_unit"])),
            issue_amount_unit=IpoAmountUnit(str(payload["issue_amount_unit"])),
            equity_share_unit=IpoShareUnit(str(payload["equity_share_unit"])),
            periods=periods,
            objects_of_issue=str(payload["objects_of_issue"]),
            objects_of_issue_page=int(payload["objects_of_issue_page"]),
            peers=peers,
            **values,
        )
    except IpoValidationError:
        raise
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        # Only the exception class name survives: a malformed payload could
        # contain arbitrary text and must not leak into errors or logs.
        raise IpoValidationError(
            f"Proposal payload is malformed ({type(exc).__name__}); it cannot "
            "become a manual-extraction revision."
        ) from exc


_CITED_FACT_SCHEMA_VERSION = "cited-financial-fact/v3"
# v2 proposals stay approvable so review queues in flight are not invalidated
# by the upgrade. They simply carry no issue terms, which leaves the issue
# unpriced exactly as before (IPO-011).
_ACCEPTED_CITED_FACT_SCHEMA_VERSIONS = frozenset(
    {"cited-financial-fact/v2", _CITED_FACT_SCHEMA_VERSION}
)
# Optional cited facts that describe the OFFER rather than the accounts. They
# are applied to the issue row on approval instead of the manual revision.
_ISSUE_TERM_FACT_FIELDS = ("price_band_high",)
_AMOUNT_UNIT_MULTIPLIERS = {
    IpoAmountUnit.INR.value: Decimal("1"),
    IpoAmountUnit.THOUSAND_INR.value: Decimal("1000"),
    IpoAmountUnit.LAKH_INR.value: Decimal("100000"),
    IpoAmountUnit.MILLION_INR.value: Decimal("1000000"),
    IpoAmountUnit.CRORE_INR.value: Decimal("10000000"),
}
_SHARE_UNIT_MULTIPLIERS = {
    IpoShareUnit.SHARES.value: Decimal("1"),
    IpoShareUnit.THOUSAND_SHARES.value: Decimal("1000"),
    IpoShareUnit.LAKH_SHARES.value: Decimal("100000"),
    IpoShareUnit.MILLION_SHARES.value: Decimal("1000000"),
    IpoShareUnit.CRORE_SHARES.value: Decimal("10000000"),
}
_FINANCIAL_FACT_FIELDS = {
    "net_worth",
    "total_debt",
    "cash",
    "cash_flow_from_operations",
    "total_assets",
    "current_liabilities",
}
_ISSUE_FACT_FIELDS = {"fresh_issue_amount", "ofs_amount"}
_SHARE_FACT_FIELDS = {"equity_shares", "post_issue_equity_shares"}


def _expected_cited_facts(
    payload: Mapping[str, Any],
) -> dict[str, tuple[Decimal, int, dt.date | None, str | None, Decimal]]:
    """Derive the exact facts that must bind every approvable numeric field.

    Beginner note:
        The proposal draft and its cited-fact receipt are independent inputs.
        Rebuilding the expected map from the draft lets approval prove that
        every value, page, period, unit, and multiplier agrees exactly, with no
        extra or missing facts.
    """
    expected: dict[
        str, tuple[Decimal, int, dt.date | None, str | None, Decimal]
    ] = {}
    financial_unit = str(payload["financial_amount_unit"])
    issue_unit = str(payload["issue_amount_unit"])
    share_unit = str(payload["equity_share_unit"])
    for index, raw_period in enumerate(payload["periods"]):
        period = dict(raw_period)
        period_end = dt.date.fromisoformat(str(period["period_end"]))
        for field in (
            "revenue",
            "ebitda",
            "pat",
            "profit_before_tax",
            "finance_cost",
        ):
            expected[f"periods[{index}].{field}"] = (
                Decimal(str(period[field])),
                int(period[f"{field}_page"]),
                period_end,
                financial_unit,
                _AMOUNT_UNIT_MULTIPLIERS[financial_unit],
            )
    for field in _PROPOSAL_VALUE_FIELDS:
        unit: str | None = None
        multiplier = Decimal("1")
        if field in _FINANCIAL_FACT_FIELDS:
            unit = financial_unit
            multiplier = _AMOUNT_UNIT_MULTIPLIERS[financial_unit]
        elif field in _ISSUE_FACT_FIELDS:
            unit = issue_unit
            multiplier = _AMOUNT_UNIT_MULTIPLIERS[issue_unit]
        elif field in _SHARE_FACT_FIELDS:
            unit = share_unit
            multiplier = _SHARE_UNIT_MULTIPLIERS[share_unit]
        expected[field] = (
            Decimal(str(payload[field])),
            int(payload[f"{field}_page"]),
            None,
            unit,
            multiplier,
        )
    # Issue terms are optional: a DRHP is filed before pricing. When the draft
    # does carry one it must be bound exactly like any other numeric fact.
    for field in _ISSUE_TERM_FACT_FIELDS:
        if payload.get(field) is None:
            continue
        page = payload.get(f"{field}_page")
        if page is None:
            # This function runs outside the caller's KeyError-to-validation
            # conversion, so a half-written payload must be rejected in the
            # project's own error vocabulary rather than escaping as a bare
            # KeyError from an admin page or an unattended approval pass.
            raise IpoValidationError(
                f"Proposal payload carries {field} without {field}_page; "
                "the citation is incomplete."
            )
        expected[field] = (
            Decimal(str(payload[field])),
            int(page),
            None,
            None,
            Decimal("1"),
        )
    for raw_peer in payload["peers"]:
        peer = dict(raw_peer)
        for metric, value in dict(peer["metrics"]).items():
            field_name = f"peer {peer['company_name']} {metric}"
            expected[field_name] = (
                Decimal(str(value)),
                int(peer["source_page"]),
                None,
                None,
                Decimal("1"),
            )
    return expected


def _source_token_decimal(token: str) -> Decimal:
    """Parse a stored printed token without permitting numeric reinterpretation."""
    text = re.sub(
        r"^(?:₹|rs\.?|inr)\s*", "", token.strip(), flags=re.IGNORECASE
    )
    parenthesized = text.startswith("(") and text.endswith(")")
    if parenthesized:
        text = text[1:-1].strip()
    value = Decimal(text.replace(",", "").replace(" ", ""))
    return -value.copy_abs() if parenthesized else value


def _validate_cited_fact_binding(
    payload: Mapping[str, Any],
    *,
    source_content_sha256: str,
    require_complete: bool = True,
) -> str:
    """Require complete typed evidence before draft values can be approved.

    Args:
        payload: Proposed manual-extraction-shaped data plus typed receipts.
        source_content_sha256: Digest of the document the proposal claims.
        require_complete: Whether every expected numeric fact must be present.

    Returns:
        The validated evidence schema version.

    Beginner note:
        This checks internal consistency only. A second approval-time step
        reparses the verified PDF and re-resolves each receipt, so an attacker
        cannot approve a self-consistent but fabricated payload.
    """
    schema_version = str(payload.get("evidence_schema_version", "")).strip()
    if schema_version not in _ACCEPTED_CITED_FACT_SCHEMA_VERSIONS:
        raise IpoValidationError(
            "This legacy proposal lacks citation-bound evidence and requires "
            "manual review/re-entry; it cannot be approved directly."
        )
    raw_facts = payload.get("cited_financial_facts")
    if not isinstance(raw_facts, list):
        raise IpoValidationError("Citation-bound financial facts are required.")
    if schema_version == "cited-financial-fact/v2" and any(
        payload.get(field) is not None for field in _ISSUE_TERM_FACT_FIELDS
    ):
        raise IpoValidationError(
            "Issue terms require the current evidence schema; this proposal "
            "must be regenerated before approval."
        )
    raw_text_evidence = payload.get("cited_text_evidence")
    if not isinstance(raw_text_evidence, list) or len(raw_text_evidence) != 1:
        raise IpoValidationError(
            "Exactly one citation-bound objects_of_issue text evidence record is required."
        )
    expected = _expected_cited_facts(payload)
    seen: set[str] = set()
    try:
        for raw_fact in raw_facts:
            fact_data = dict(raw_fact)
            fact = CitedFinancialFact(
                field_name=str(fact_data["field_name"]),
                value=Decimal(str(fact_data["value"])),
                unit=(
                    str(fact_data["unit"])
                    if fact_data.get("unit") is not None
                    else None
                ),
                unit_multiplier=Decimal(str(fact_data["unit_multiplier"])),
                period_end=(
                    dt.date.fromisoformat(str(fact_data["period_end"]))
                    if fact_data.get("period_end") is not None
                    else None
                ),
                document_sha256=str(fact_data["document_sha256"]),
                page_number=int(fact_data["page_number"]),
                location=str(fact_data["location"]),
                source_token=str(fact_data["source_token"]),
                confidence=Confidence(str(fact_data["confidence"])),
                verification_reasons=tuple(fact_data.get("verification_reasons", ())),
            )
            if fact.field_name in seen or fact.field_name not in expected:
                raise IpoValidationError(
                    "Citation-bound financial facts contain duplicate or unknown fields."
                )
            seen.add(fact.field_name)
            value, page, period_end, unit, multiplier = expected[fact.field_name]
            if (
                fact.value != value
                or fact.page_number != page
                or fact.period_end != period_end
                or fact.unit != unit
                or fact.unit_multiplier != multiplier
                or fact.document_sha256 != source_content_sha256
                or _source_token_decimal(fact.source_token) != fact.value
            ):
                raise IpoValidationError(
                    "Citation-bound financial facts do not match the proposal draft."
                )
            if not re.fullmatch(
                r"(?:text-line:\d+|table:\d+:row:\d+:cell:\d+)",
                fact.location,
            ):
                raise IpoValidationError(
                    "Citation-bound financial facts have an invalid span identity."
                )
    except IpoValidationError:
        raise
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise IpoValidationError(
            "Citation-bound financial facts are malformed and require review."
        ) from exc
    if require_complete and seen != expected.keys():
        raise IpoValidationError(
            "Citation-bound financial facts are incomplete and require review."
        )
    try:
        text_data = dict(raw_text_evidence[0])
        text_evidence = CitedTextEvidence(
            field_name=str(text_data["field_name"]),
            document_sha256=str(text_data["document_sha256"]),
            page_number=int(text_data["page_number"]),
            location=str(text_data["location"]),
            source_text=str(text_data["source_text"]),
            confidence=Confidence(str(text_data["confidence"])),
            verification_reasons=tuple(text_data.get("verification_reasons", ())),
        )
        if (
            text_evidence.field_name != "objects_of_issue"
            or text_evidence.document_sha256 != source_content_sha256
            or text_evidence.page_number != int(payload["objects_of_issue_page"])
            or " ".join(text_evidence.source_text.split())
            != " ".join(str(payload["objects_of_issue"]).split())
        ):
            raise IpoValidationError(
                "Citation-bound objects_of_issue text evidence does not match the proposal draft."
            )
        if not re.fullmatch(
            r"(?:text-line:\d+|table:\d+:row:\d+:cell:\d+)",
            text_evidence.location,
        ):
            raise IpoValidationError(
                "Citation-bound objects_of_issue text evidence has an invalid span identity."
            )
    except IpoValidationError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise IpoValidationError(
            "Citation-bound objects_of_issue text evidence is malformed and requires review."
        ) from exc
    return schema_version


def _verify_cited_receipts_from_cached_pdf(
    payload: Mapping[str, Any],
    *,
    source_content_sha256: str,
    cache_root: Path,
    file_path: str,
) -> None:
    """Reparse verified bytes and re-resolve every source receipt.

    Beginner note:
        Receipts are claims until checked against the immutable cached PDF.
        Running this at both submission and approval closes the time gap in
        which a document row or cache file could change after extraction.
    """
    # Lazy imports avoid the existing extractor -> repository cycle while
    # keeping this authority check at both public persistence boundaries.
    from backend.ipo.agents.financial_extractor import (
        verify_cited_receipts_against_pages,
    )
    from backend.ipo.documents.table_extractor import (
        IpoDocumentParseError,
        extract_document_pages,
    )

    try:
        pages = extract_document_pages(cache_root / file_path)
    except IpoDocumentParseError as exc:
        raise IpoValidationError(
            "Proposal receipt verification could not parse the verified cached PDF."
        ) from exc
    if not verify_cited_receipts_against_pages(
        payload,
        pages,
        source_content_sha256=source_content_sha256,
    ):
        raise IpoValidationError(
            "Proposal receipts do not match the verified cached PDF source pages."
        )


def _proposal_semantic_fingerprint(
    *,
    payload: Mapping[str, Any],
    source_content_sha256: str,
    evidence_schema_version: str,
    model_version: str,
    agent_model: str,
) -> str:
    """Hash normalized semantic evidence without volatile row identifiers.

    Beginner note:
        Ordering differences in peer rows or cited facts do not create a new
        proposal, but a changed source digest, schema, model, or value does.
        This produces content-based idempotency across retries and databases.
    """
    normalized_value = normalize_secret_safe_json(dict(payload))
    if not isinstance(normalized_value, dict):  # pragma: no cover - input is a mapping
        raise IpoValidationError("Proposal payload normalization failed.")
    normalized = cast(dict[str, Any], normalized_value)
    facts = normalized.get("cited_financial_facts")
    if isinstance(facts, list):
        typed_facts = cast(list[dict[str, Any]], facts)
        normalized["cited_financial_facts"] = sorted(
            typed_facts,
            key=lambda fact: json.dumps(
                fact, sort_keys=True, separators=(",", ":"), ensure_ascii=True
            ),
        )
    peers = normalized.get("peers")
    if isinstance(peers, list):
        typed_peers = cast(list[dict[str, Any]], peers)
        normalized["peers"] = sorted(
            typed_peers,
            key=lambda peer: str(peer.get("company_name", "")).casefold(),
        )
    canonical = json.dumps(
        {
            "source_content_sha256": source_content_sha256,
            "evidence_schema_version": evidence_schema_version,
            "model_version": str(model_version),
            "agent_model": str(agent_model),
            "payload": normalized,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _extraction_proposal_record(row: Any) -> IpoExtractionProposalRecord:
    """Reassemble one proposal ORM row into a detached typed record.

    Beginner note:
        Reviewed proposals may outlive a deleted document, so the document
        identifier is intentionally nullable while the snapshotted URL and SHA
        remain available for audit.
    """
    return IpoExtractionProposalRecord(
        id=row.id,
        issue_id=row.issue_id,
        document_id=row.document_id,
        company_name=row.issue.company_name,
        document_url=row.document_url_snapshot,
        status=IpoExtractionProposalStatus(row.status),
        payload=dict(row.payload_json),
        confidence=Confidence(row.confidence),
        needs_review_reasons=tuple(row.needs_review_reasons_json),
        model_version=row.model_version,
        agent_model=row.agent_model,
        source_content_sha256=row.source_content_sha256,
        page_count=row.page_count,
        created_at=_utc(row.created_at),
        reviewed_by_email=row.reviewed_by_email,
        reviewed_at=_utc(row.reviewed_at) if row.reviewed_at is not None else None,
        review_note=row.review_note,
        manual_extraction_id=row.manual_extraction_id,
        evidence_schema_version=row.evidence_schema_version,
        semantic_fingerprint=row.semantic_fingerprint,
        baseline_manual_revision=row.baseline_manual_revision,
    )


def submit_extraction_proposal(
    issue_id: int,
    document_id: int,
    *,
    payload: Mapping[str, Any],
    confidence: Confidence,
    needs_review_reasons: tuple[str, ...],
    model_version: str,
    agent_model: str,
    source_content_sha256: str,
    page_count: int,
    baseline_context: IpoManualEditContext | None = None,
    data_dir: Path | None = None,
    session_factory: SessionFactory = session_scope,
) -> IpoExtractionProposalRecord:
    """Queue one citation-bound draft with its original host authority baseline.

    Args:
        issue_id: Parent issue owning the selected source.
        document_id: Registered DRHP/RHP source identifier.
        payload: Model-proposed values plus independently verified source receipts.
        confidence: Host-derived factual matching confidence, not source authority.
        needs_review_reasons: Unresolved verifier notes for human review.
        model_version: Extraction contract version.
        agent_model: Model identity retained in the immutable proposal receipt.
        source_content_sha256: Digest of the exact PDF used during extraction.
        page_count: Positive count of parsed source pages.
        baseline_context: Context captured before parsing and agent retries. None
            stays explicitly unknown; submission never infers current authority.
        data_dir: Verified document-cache root override.
        session_factory: Caller-visible short transaction scopes.

    Returns:
        A detached pending proposal retaining the original manual generation,
        even if a human correction committed while extraction was in progress.

    Raises:
        IpoNotFoundError: If the owning issue no longer exists.
        IpoProposalConflictError: For a pending or semantic duplicate proposal.
        IpoValidationError: For invalid shape, citations, source binding or bytes.

    Beginner note:
        Shape and PDF receipts are verified before persistence. Baseline freshness
        never creates new semantic content: an identical old proposal is not
        rewritten or silently granted a newer baseline. Preserving the original
        generation retains drafted work while final approval rejects stale work.
        One pending proposal per source is still enforced by the partial index.
    """
    if baseline_context is not None and (
        baseline_context.issue.id != issue_id or baseline_context.document.id != document_id
        or baseline_context.document.content_sha256 != source_content_sha256
    ):
        raise IpoValidationError("The proposal baseline is bound to a different issue or source.")
    _proposal_payload_to_manual_data(payload, document_id)
    evidence_schema_version = _validate_cited_fact_binding(
        payload,
        source_content_sha256=source_content_sha256,
    )
    fingerprint = _proposal_semantic_fingerprint(
        payload=payload,
        source_content_sha256=source_content_sha256,
        evidence_schema_version=evidence_schema_version,
        model_version=model_version,
        agent_model=agent_model,
    )
    with session_factory() as session:
        if get_ipo_issue(session, issue_id) is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        document_row = get_ipo_document(session, issue_id, document_id)
        if document_row is None:
            raise IpoValidationError(
                f"Source document {document_id} does not belong to IPO issue {issue_id}."
            )
        document = _document_record(document_row)
        if baseline_context is not None and not same_source(baseline_context.document, document):
            raise IpoValidationError("The extraction source changed after baseline capture.")
        if document.content_sha256 != source_content_sha256:
            raise IpoValidationError(
                "Proposal source SHA does not match the current document."
            )
        if get_pending_ipo_extraction_proposal_for_document(session, document_id) is not None:
            raise IpoProposalConflictError(
                "pending_proposal_exists",
                f"Document {document_id} already has a pending extraction proposal."
            )
        if (
            get_ipo_extraction_proposal_by_semantic_fingerprint(
                session, document_id, fingerprint
            )
            is not None
        ):
            raise IpoProposalConflictError(
                "identical_proposal",
                f"Document {document_id} already has an identical proposal.",
            )

    cache_root = Path(data_dir) if data_dir is not None else get_settings().data_dir
    try:
        verified = verify_cached_document_file(document, data_dir=cache_root)
    except IpoDocumentDownloadError as exc:
        raise IpoValidationError(
            "Proposal submission requires a verified cached PDF."
        ) from exc
    if verified.content_sha256 != source_content_sha256:
        raise IpoValidationError(
            "Proposal source SHA does not match verified cached bytes."
        )
    _verify_cited_receipts_from_cached_pdf(
        payload,
        source_content_sha256=source_content_sha256,
        cache_root=cache_root,
        file_path=verified.file_path,
    )

    values = {
        "status": IpoExtractionProposalStatus.PENDING.value,
        "baseline_manual_revision": baseline_context.manual_revision if baseline_context is not None else None,
        "document_url_snapshot": document.document_url,
        "payload_json": normalize_secret_safe_json(dict(payload)),
        "evidence_schema_version": evidence_schema_version,
        "semantic_fingerprint": fingerprint,
        "confidence": _parse_confidence(confidence).value,
        "needs_review_reasons_json": [
            str(reason) for reason in needs_review_reasons
        ],
        "model_version": str(model_version),
        "agent_model": str(agent_model),
        "source_content_sha256": str(source_content_sha256),
        "page_count": int(page_count),
    }
    with session_factory() as session:
        if not lock_ipo_scoring_state(session, issue_id):
            raise IpoValidationError("IPO issue is missing its required manual baseline state.")
        current = get_ipo_document(session, issue_id, document_id)
        if (
            current is None
            or not same_source(document, _document_record(current))
            or current.document_url != document.document_url
            or current.document_type != document.document_type
            or current.content_sha256 != verified.content_sha256
            or current.file_path != verified.file_path
        ):
            raise IpoValidationError(
                "The selected IPO source document changed before proposal submission."
            )
        row = try_insert_ipo_extraction_proposal(
            session,
            issue_id,
            document_id,
            values,
        )
        if row is None:
            if (
                get_pending_ipo_extraction_proposal_for_document(
                    session, document_id
                )
                is not None
            ):
                raise IpoProposalConflictError(
                    "pending_proposal_exists",
                    f"Document {document_id} already has a pending extraction proposal.",
                )
            raise IpoProposalConflictError(
                "identical_proposal",
                f"Document {document_id} already has an identical proposal.",
            )
        return _extraction_proposal_record(row)


def _parse_confidence(value: Confidence | str) -> Confidence:
    """Accept an enum or its string value and return one strict member."""
    return value if isinstance(value, Confidence) else Confidence(str(value))


def list_extraction_proposals(
    *,
    issue_id: int | None = None,
    status: IpoExtractionProposalStatus | None = None,
    session_factory: SessionFactory = session_scope,
) -> list[IpoExtractionProposalRecord]:
    """List proposals newest-first, optionally narrowed by issue or status.

    Beginner note:
        This includes legacy and reviewed history as well as pending work. The
        UI can therefore show why a document was rejected or why an older
        proposal now requires manual re-entry.
    """
    with session_factory() as session:
        rows = list_ipo_extraction_proposal_rows(
            session,
            issue_id=issue_id,
            status=status.value if status is not None else None,
        )
        return [_extraction_proposal_record(row) for row in rows]


def approve_extraction_proposal(
    proposal_id: int,
    *,
    reviewed_by_email: str,
    data_dir: Path | None = None,
    require_current_candidate: bool = False,
    acknowledged_authority: Collection[str] = (),
    now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    audit_recorder: AuditRecorder = record_audit_event,
    session_factory: SessionFactory = session_scope,
) -> IpoManualExtractionRecord:
    """Convert one pending proposal into an immutable manual-extraction revision.

    Args:
        proposal_id: Pending host-verified proposal selected for review.
        reviewed_by_email: Trusted caller's reviewer identity, recorded as the
            evidence author. Authentication and action authorization belong to
            the calling application, not to model-controlled proposal text.
        data_dir: Verified document-cache root; defaults to runtime settings.
        require_current_candidate: True for automation. Adds current prospectus,
            confidence, review-reason and issue-term checks under the issue lock.
            False is the explicit human-review path and still checks the captured
            manual baseline, ownership, source identity, hashes and citations.
        acknowledged_authority: Tokens from ``required_authority_acknowledgements``
            that the human reviewer explicitly accepted (noncurrent or ambiguous
            chronology, unknown prior source, changed stored terms). Every token
            recomputed under the lock must be present. Has no effect in automatic
            mode and never bypasses baseline checks.
        now: Callable returning an aware review timestamp.
        audit_recorder: Best-effort recorder invoked after the write commits.
        session_factory: Caller-owned transaction context factory.

    Returns:
        The complete immutable manual revision committed with the proposal's
        approved state and any verified issue terms.

    Raises:
        IpoNotFoundError: If the proposal or owning issue no longer exists.
        IpoProposalConflictError: If the manual baseline is unknown/stale or an
            automatic candidate lacks current source or issue-term authority.
        IpoValidationError: If actor, clock, payload, source bytes, citations or
            pending review state fail validation. No partial revision commits.

    Beginner note:
        Approval is an attestation: the reviewer becomes ``entered_by_email``
        on the resulting revision, exactly as if they had typed the values
        themselves. The conversion replays the full manual-submission path —
        strict payload validation plus re-verification of the cached PDF bytes
        — so scoring can never tell (and never needs to know) that an agent
        drafted the numbers. The manual header, child rows, and proposal
        compare-and-set share one transaction, so losing a concurrent review
        race rolls the attempted revision back completely.
    """
    reviewer = _manual_email(reviewed_by_email)
    if (
        isinstance(acknowledged_authority, str)
        or not isinstance(acknowledged_authority, Collection)
        or not all(isinstance(token, str) for token in acknowledged_authority)
    ):
        # A bare string or a legacy boolean must never pass as acknowledgement.
        raise IpoValidationError("Authority acknowledgements must be a collection of decision tokens.")
    acknowledged = frozenset(acknowledged_authority)
    reviewed_at = now()
    if not isinstance(reviewed_at, dt.datetime) or reviewed_at.tzinfo is None:
        raise IpoValidationError(
            "The proposal-review clock must return a timezone-aware datetime."
        )
    reviewed_at = reviewed_at.astimezone(dt.UTC)
    with session_factory() as session:
        row = get_ipo_extraction_proposal(session, proposal_id)
        if row is None:
            raise IpoNotFoundError(f"Extraction proposal {proposal_id} was not found.")
        record = _extraction_proposal_record(row)
        if row.document is None or record.document_id is None:
            raise IpoValidationError(
                f"Extraction proposal {proposal_id} is stale because its document "
                "is no longer current."
            )
        document = _document_record(row.document)
    if record.status is not IpoExtractionProposalStatus.PENDING:
        raise IpoValidationError(
            f"Extraction proposal {proposal_id} was already {record.status.value}."
        )
    if record.evidence_schema_version not in _ACCEPTED_CITED_FACT_SCHEMA_VERSIONS:
        raise IpoValidationError(
            "This legacy proposal requires manual review/re-entry and cannot be "
            "approved directly."
        )
    _validate_cited_fact_binding(
        record.payload,
        source_content_sha256=record.source_content_sha256,
    )
    if document.document_url != record.document_url or document.document_type not in {"drhp", "rhp"}:
        raise IpoValidationError("The proposal source identity changed; use fresh manual review.")
    if document.content_sha256 != record.source_content_sha256:
        raise IpoValidationError(
            f"Extraction proposal {proposal_id} is stale because its source SHA "
            "does not match the current document."
        )
    data = _proposal_payload_to_manual_data(record.payload, document.id)
    cache_root = Path(data_dir) if data_dir is not None else get_settings().data_dir
    try:
        verified = verify_cached_document_file(document, data_dir=cache_root)
    except IpoDocumentDownloadError as exc:
        raise IpoValidationError(
            "Proposal approval requires verified cached source bytes."
        ) from exc
    if verified.content_sha256 != record.source_content_sha256:
        raise IpoValidationError(
            f"Extraction proposal {proposal_id} is stale because cached bytes changed."
        )
    _verify_cited_receipts_from_cached_pdf(
        record.payload,
        source_content_sha256=record.source_content_sha256,
        cache_root=cache_root,
        file_path=verified.file_path,
    )

    with session_factory() as session:
        if not lock_ipo_scoring_state(session, record.issue_id):
            raise IpoValidationError("IPO issue is missing its required manual baseline state.")
        current_proposal = get_ipo_extraction_proposal(session, proposal_id)
        if (
            current_proposal is None
            or current_proposal.status
            != IpoExtractionProposalStatus.PENDING.value
        ):
            raise IpoValidationError(
                f"Extraction proposal {proposal_id} was reviewed concurrently."
            )
        if _extraction_proposal_record(current_proposal) != record:
            raise IpoValidationError("The proposal changed before approval; reload its review.")
        _check_manual_baseline(record.baseline_manual_revision, get_ipo_manual_revision(session, record.issue_id))
        current_document = get_ipo_document(session, record.issue_id, document.id)
        if (
            current_document is None
            or not same_source(document, _document_record(current_document))
            or current_document.document_url != document.document_url
            or current_document.document_type != document.document_type
            or current_document.content_sha256 != verified.content_sha256
            or current_document.file_path != verified.file_path
        ):
            raise IpoValidationError(
                f"Extraction proposal {proposal_id} is stale because its document "
                "changed before approval."
            )
        current_record = _document_record(current_document)
        authority = _review_authority(session, record, current_record)
        issue_term_values = authority.issue_term_values
        inventory = authority.inventory
        is_current = authority.is_current
        unknown_prior_source = authority.unknown_prior_source
        conflicting_terms = authority.conflicting_terms
        proposed_high = issue_term_values.get("price_band_high")
        if authority.price_band_low is not None and proposed_high is not None and (
            proposed_high < authority.price_band_low
        ):
            raise IpoValidationError("The proposed cap price is below the recorded price-band floor.")
        # Every authority input is read after the shared lock and before inserting
        # evidence. Human acknowledgement cannot bypass the earlier baseline,
        # source/citation checks, or weaken the strict automatic mode.
        if require_current_candidate:
            if record.confidence is not Confidence.HIGH or record.needs_review_reasons:
                raise IpoProposalConflictError(
                    "proposal_needs_review", "The extraction still requires human factual review."
                )
            if not is_current:
                raise IpoProposalConflictError(
                    "noncurrent_source", "The proposal is not bound to one unambiguous current prospectus."
                )
            # Public proposal insertion takes this same state lock. Fresh pending
            # rows therefore include a writer that won before verification ended,
            # while later writers wait until our complete evidence commit finishes.
            pending_cohort = [_extraction_proposal_record(row) for row in list_ipo_extraction_proposal_rows(
                session, issue_id=record.issue_id, status=IpoExtractionProposalStatus.PENDING.value,
            )]
            if has_conflicting_current_terms(record, inventory, pending_cohort):
                raise IpoProposalConflictError(
                    "conflicting_proposal_terms", "Current prospectus proposals contain conflicting issue terms."
                )
            if unknown_prior_source:
                raise IpoProposalConflictError(
                    "unknown_prior_manual_source", "The prior manual source requires human chronology review."
                )
            if conflicting_terms:
                raise IpoProposalConflictError(
                    "conflicting_issue_terms", "Verified proposal terms conflict with the recorded issue."
                )
        elif not {decision.token for decision in authority.decisions} <= acknowledged:
            # Every change recomputed under the lock must have been accepted.
            # A newer prospectus or changed term since the reviewer looked
            # yields a new token, so an old acknowledgement cannot cover it.
            raise IpoProposalConflictError(
                "authority_decision_required",
                "An explicit human decision is required for this source chronology or changed issue terms. "
                "Reload the proposal to review the current authority changes.",
            )
        inserted = insert_ipo_manual_extraction(
            session,
            record.issue_id,
            _manual_header_values(
                data,
                document=current_record,
                entered_by_email=reviewer,
                submitted_at=reviewed_at,
            ),
            _manual_period_values(data),
            _manual_peer_values(data),
        )
        # Issue terms live on the issue row, not the manual revision, but they
        # were verified by the same citation machinery. Applying them here
        # keeps the revision, the issue update, and the proposal transition in
        # one transaction, so a concurrent-review rollback undoes all three.
        if issue_term_values:
            update_ipo_issue_row(session, record.issue_id, issue_term_values)
        marked = mark_ipo_extraction_proposal_reviewed(
            session,
            proposal_id,
            {
                "status": IpoExtractionProposalStatus.APPROVED.value,
                "reviewed_by_email": reviewer,
                "reviewed_at": reviewed_at,
                "manual_extraction_id": inserted.id,
            },
        )
        if marked is None:
            raise IpoValidationError(
                f"Extraction proposal {proposal_id} was reviewed concurrently; "
                "the attempted manual revision was rolled back."
            )
        revision = _manual_record(inserted)
    log_event(
        logger,
        EVENT_IPO_MANUAL_EXTRACTION_SUBMITTED,
        issue_id=record.issue_id,
        extraction_id=revision.id,
        document_id=document.id,
        period_count=len(revision.periods),
        peer_count=len(revision.peers),
    )
    log_event(
        logger,
        EVENT_IPO_EXTRACTION_PROPOSAL_REVIEWED,
        proposal_id=proposal_id,
        issue_id=record.issue_id,
        decision=IpoExtractionProposalStatus.APPROVED.value,
        manual_extraction_id=revision.id,
    )
    with suppress(Exception):
        audit_recorder(
            event=EVENT_IPO_MANUAL_EXTRACTION_SUBMITTED,
            user_email=reviewer,
            metadata={
                "issue_id": record.issue_id,
                "extraction_id": revision.id,
                "document_id": document.id,
                "period_count": len(revision.periods),
                "peer_count": len(revision.peers),
            },
            session_factory=session_factory,
        )
    with suppress(Exception):
        audit_recorder(
            event=EVENT_IPO_EXTRACTION_PROPOSAL_REVIEWED,
            user_email=reviewer,
            metadata={
                "proposal_id": proposal_id,
                "issue_id": record.issue_id,
                "decision": IpoExtractionProposalStatus.APPROVED.value,
                "manual_extraction_id": revision.id,
            },
            session_factory=session_factory,
        )
    return revision


@dataclass(frozen=True)
class _AuthorityReview:
    """Authority facts for one proposal, read inside the caller's transaction.

    Beginner note:
        Approval (under the issue lock) and the review page (a plain read) both
        build this from the same code, so the page can never offer a different
        set of decisions than the ones approval will demand.
    """

    issue_term_values: dict[str, Decimal]
    inventory: list[IpoDocumentRecord]
    is_current: bool
    unknown_prior_source: bool
    conflicting_terms: bool
    price_band_low: Decimal | None
    decisions: tuple[IpoAuthorityDecision, ...]


def _review_authority(session: Any, record: IpoExtractionProposalRecord, source: IpoDocumentRecord) -> _AuthorityReview:
    """Compute chronology, prior-source and issue-term authority for a proposal.

    Args:
        session: Caller-owned transaction (locked for approval, plain for display).
        record: The pending proposal being reviewed.
        source: The proposal's own registered source document.

    Returns:
        The facts automatic approval checks, plus the human decisions a reviewer
        must acknowledge, each with a token naming exactly what would change.

    Raises:
        IpoNotFoundError: If the owning issue no longer exists.
    """
    issue_term_values = {
        field: Decimal(str(record.payload[field]))
        for field in _ISSUE_TERM_FACT_FIELDS
        if record.payload.get(field) is not None
    }
    inventory = [_document_record(row) for row in list_ipo_document_rows(session, record.issue_id)]
    current_id = current_document_id(inventory)
    is_current = current_id == source.id
    latest_manual = get_latest_ipo_manual_extraction(session, record.issue_id)
    dated_sources = {item.id: item for item in inventory
                     if item.document_type in {"drhp", "rhp"} and item.filing_date is not None}
    prior_source = (dated_sources.get(latest_manual.source_document_id)
                    if latest_manual is not None and latest_manual.source_document_id is not None else None)
    unknown_prior_source = latest_manual is not None and (
        prior_source is None or prior_source.document_url != latest_manual.source_document_url
        or prior_source.content_sha256 != latest_manual.source_content_sha256
    )
    current_issue = get_ipo_issue(session, record.issue_id)
    if current_issue is None:
        raise IpoNotFoundError(f"IPO issue {record.issue_id} was not found.")
    changed_terms = {
        field: (getattr(current_issue, field), proposed)
        for field, proposed in issue_term_values.items()
        if getattr(current_issue, field) is not None and getattr(current_issue, field) != proposed
    }
    decisions: list[IpoAuthorityDecision] = []
    if not is_current:
        current_label = str(current_id) if current_id is not None else "ambiguous"
        decisions.append(IpoAuthorityDecision(
            token=f"noncurrent_source:proposal_document={source.id}:current={current_label}",
            description=(
                f"This proposal's prospectus (document #{source.id}) is not the current one; "
                + (f"the current prospectus is document #{current_id}." if current_id is not None
                   else "no single current prospectus can be determined from the filing dates.")
            ),
        ))
    if unknown_prior_source and latest_manual is not None:
        decisions.append(IpoAuthorityDecision(
            token=f"unknown_prior_source:manual_revision={latest_manual.id}",
            description=(
                f"The latest saved evidence (revision #{latest_manual.id}) comes from a source whose "
                "chronology cannot be verified."
            ),
        ))
    for field, (stored, proposed) in sorted(changed_terms.items()):
        decisions.append(IpoAuthorityDecision(
            token=f"changed_issue_terms:{field}:{stored}->{proposed}",
            description=f"The recorded {field.replace('_', ' ')} {stored} would change to {proposed}.",
        ))
    return _AuthorityReview(
        issue_term_values=issue_term_values,
        inventory=inventory,
        is_current=is_current,
        unknown_prior_source=unknown_prior_source,
        conflicting_terms=bool(changed_terms),
        price_band_low=current_issue.price_band_low,
        decisions=tuple(decisions),
    )


def required_authority_acknowledgements(
    proposal_id: int, *, session_factory: SessionFactory = session_scope
) -> tuple[IpoAuthorityDecision, ...]:
    """List the authority changes a human must accept before approving a proposal.

    Args:
        proposal_id: Pending proposal shown on the review page.
        session_factory: Short read transaction factory.

    Returns:
        Decisions whose tokens the reviewer passes back as
        ``acknowledged_authority``; empty when approval needs no acknowledgement.

    Raises:
        IpoNotFoundError: If the proposal or its issue no longer exists.

    Beginner note:
        This is the single source of truth for the review page's checkbox, so
        the UI cannot drift from the policy approval enforces. Approval
        recomputes the same decisions under the issue lock, so anything that
        changes in between produces a token the reviewer has not accepted.
    """
    with session_factory() as session:
        row = get_ipo_extraction_proposal(session, proposal_id)
        if row is None:
            raise IpoNotFoundError(f"Extraction proposal {proposal_id} was not found.")
        if row.document is None:
            return ()
        return _review_authority(session, _extraction_proposal_record(row), _document_record(row.document)).decisions


def reject_extraction_proposal(
    proposal_id: int,
    *,
    reviewed_by_email: str,
    reason: str,
    now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    audit_recorder: AuditRecorder = record_audit_event,
    session_factory: SessionFactory = session_scope,
) -> IpoExtractionProposalRecord:
    """Reject one pending proposal while keeping attributable audit history.

    Beginner note:
        Rejection changes only lifecycle metadata; it never deletes or mutates
        the original draft. The compare-and-set update also prevents two
        reviewers from recording conflicting decisions.
    """
    reviewer = _manual_email(reviewed_by_email)
    note = str(reason).strip()
    if not note:
        raise IpoValidationError("A rejection requires a non-empty reason.")
    with session_factory() as session:
        marked = mark_ipo_extraction_proposal_reviewed(
            session,
            proposal_id,
            {
                "status": IpoExtractionProposalStatus.REJECTED.value,
                "reviewed_by_email": reviewer,
                "reviewed_at": now().astimezone(dt.UTC),
                "review_note": str(redact_text(note)),
            },
        )
        if marked is None:
            raise IpoValidationError(
                f"Extraction proposal {proposal_id} is not pending review."
            )
        record = _extraction_proposal_record(marked)
    log_event(
        logger,
        EVENT_IPO_EXTRACTION_PROPOSAL_REVIEWED,
        proposal_id=proposal_id,
        issue_id=record.issue_id,
        decision=IpoExtractionProposalStatus.REJECTED.value,
    )
    audit_recorder(
        event=EVENT_IPO_EXTRACTION_PROPOSAL_REVIEWED,
        user_email=reviewer,
        metadata={
            "proposal_id": proposal_id,
            "issue_id": record.issue_id,
            "decision": IpoExtractionProposalStatus.REJECTED.value,
        },
        session_factory=session_factory,
    )
    return record


def _evaluation_record(score_row: Any, recommendation_row: Any) -> IpoEvaluationRecord:
    """Reassemble two ORM rows into one detached public evaluation.

    Beginner note:
        Score arithmetic and recommendation policy are stored one-to-one but in
        separate tables. This adapter reconstructs their complete breakdown and
        caution receipts before the database session closes.
    """
    breakdown = tuple(
        ScoreBreakdownItem(
            factor=str(entry["factor"]),
            weight=int(entry["weight"]),
            normalized_score=(
                Decimal(str(entry["normalized_score"]))
                if entry.get("normalized_score") is not None
                else None
            ),
            missing=bool(entry["missing"]),
            weighted_contribution=Decimal(
                str(entry["weighted_contribution"])
            ),
            evidence_reason=(
                str(entry["evidence_reason"])
                if entry.get("evidence_reason") is not None
                else None
            ),
        )
        for entry in score_row.breakdown_json
    )
    result = IpoRecommendationResult(
        company_name=score_row.issue.company_name,
        score=score_row.total_score,
        recommendation=Recommendation(recommendation_row.recommendation),
        recommendation_type=recommendation_row.recommendation_type,
        confidence=Confidence(recommendation_row.confidence),
        reasons=tuple(recommendation_row.reasons_json),
        missing_data=tuple(recommendation_row.missing_data_json),
        source_documents=tuple(recommendation_row.source_documents_json),
        # Legacy ipo-001-v1 rows carry the server-default empty list here, so
        # this rebuild works identically for pre- and post-IPO-006 history.
        caution_flags=tuple(
            IpoCautionFlag(
                name=entry["name"],
                status=IpoCautionFlagStatus(entry["status"]),
                evidence=entry["evidence"],
            )
            for entry in recommendation_row.caution_flags_json
        ),
        breakdown=breakdown,
    )
    return IpoEvaluationRecord(
        issue_id=score_row.issue_id,
        score_id=score_row.id,
        recommendation_id=recommendation_row.id,
        model_version=score_row.model_version,
        scored_at=_utc(score_row.scored_at),
        result=result,
        inputs_fingerprint=score_row.inputs_fingerprint,
        contributions={
            name: Decimal(str(value))
            for name, value in score_row.contributions_json.items()
        },
    )


def _evaluate_issue_once(
    issue_id: int,
    score_input: IpoScoreInput,
    *,
    caution_flags: IpoCautionFlagReport | None = None,
    inputs_fingerprint: str | None = None,
    model_version: str = "ipo-001-v1",
    session_factory: SessionFactory = session_scope,
    expected_revision: int | None = None,
    publication_check: Callable[[], None] | None = None,
) -> tuple[IpoEvaluationRecord, bool]:
    """Persist one immutable evaluation and optionally publish verified selection.

    Args:
        issue_id: Owner of all supplied source documents and resulting receipts.
        score_input: Derived scorecard; public legacy callers remain history-only.
        caution_flags: Optional caution receipt used by recommendation derivation.
        inputs_fingerprint: Semantic identity of the complete detached inputs.
        model_version: Version persisted without modifying older history.
        session_factory: Caller-owned write scope for this single attempt.
        expected_revision: Service-only captured revision enabling guarded publication.
        publication_check: Optional service callback rejecting clock eligibility drift.

    Returns:
        The complete immutable pair and whether a new pair was inserted.

    Raises:
        IpoNotFoundError: If the issue no longer exists.
        IpoScoringConflictError: If revision or live time eligibility changed.
        IpoValidationError: If company/source ownership fails or an existing pair's
            payload differs from the complete freshly derived candidate.

    Beginner note:
        Conditional state UPDATE precedes subordinate reads and nested insertion,
        holding the lock through commit. It establishes SQLite's outer transaction
        so a late callback/selection failure also rolls back the saved pair. The
        public evaluate_issue API never passes revision authority and cannot certify
        caller-invented scorecards. Retry ownership stays with the scoring service.
    """
    score_result = score_ipo(score_input)
    recommendation = build_recommendation(score_result, caution_flags=caution_flags)

    with session_factory() as session:
        if expected_revision is not None and not lock_ipo_scoring_state(
            session, issue_id, expected_revision=expected_revision
        ):
            if get_ipo_issue(session, issue_id) is None:
                raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
            raise IpoScoringConflictError("IPO inputs changed before publication.")
        issue = get_ipo_issue(session, issue_id)
        if issue is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        if issue.company_name.casefold() != score_input.company_name.casefold():
            raise IpoValidationError(
                "score_input.company_name must match the persisted IPO issue company_name."
            )
        registered_urls = {
            row.document_url for row in list_ipo_document_rows(session, issue_id)
        }
        unregistered = [
            url for url in score_input.source_documents if url not in registered_urls
        ]
        if unregistered:
            raise IpoValidationError(
                "Every source document must be registered to the IPO issue; "
                f"not registered: {', '.join(unregistered)}."
            )

        score_values = {
            "business_quality": score_input.business_quality.score,
            "financial_growth": score_input.financial_growth.score,
            "return_ratios": score_input.return_ratios.score,
            "valuation": score_input.valuation.score,
            "qib_subscription": score_input.qib_subscription.score,
            "promoter_quality": score_input.promoter_quality.score,
            "gmp_sentiment": score_input.gmp_sentiment.score,
            "total_score": score_result.score,
            "contributions_json": normalize_secret_safe_json(
                dict(score_result.contributions)
            ),
            "breakdown_json": normalize_secret_safe_json(
                [
                    {
                        "factor": item.factor,
                        "weight": item.weight,
                        "normalized_score": (
                            str(item.normalized_score)
                            if item.normalized_score is not None
                            else None
                        ),
                        "missing": item.missing,
                        "weighted_contribution": str(
                            item.weighted_contribution
                        ),
                        "evidence_reason": item.evidence_reason,
                    }
                    for item in score_result.breakdown
                ]
            ),
            "missing_data_json": list(score_result.missing_data),
            "reasons_json": list(score_result.reasons),
            "model_version": model_version,
            "inputs_fingerprint": inputs_fingerprint,
        }
        recommendation_values = {
            "recommendation": recommendation.recommendation.value,
            "recommendation_type": recommendation.recommendation_type,
            "confidence": recommendation.confidence.value,
            "reasons_json": list(recommendation.reasons),
            "missing_data_json": list(recommendation.missing_data),
            "source_documents_json": list(recommendation.source_documents),
            "caution_flags_json": [
                {"name": flag.name, "status": flag.status.value, "evidence": flag.evidence}
                for flag in recommendation.caution_flags
            ],
        }
        # Look up an existing semantic receipt first. Relying on the unique index
        # alone made every unchanged re-run raise a unique violation inside a
        # savepoint (logged as an ERROR by PostgreSQL, burning a sequence value).
        # The IntegrityError path inside insert_ipo_evaluation still settles the
        # genuine race where two writers insert the same fingerprint at once.
        existing = (
            get_ipo_evaluation_rows_by_fingerprint(
                session, issue_id, model_version=model_version, inputs_fingerprint=inputs_fingerprint
            )
            if inputs_fingerprint
            else None
        )
        if existing is not None:
            score_row, recommendation_row, inserted = existing[0], existing[1], False
        else:
            score_row, recommendation_row, inserted = insert_ipo_evaluation(
                session, issue_id, score_values, recommendation_values
            )
        if expected_revision is not None:
            # A legacy caller can claim the same fingerprint for arbitrary factors.
            # Check full content under the lock before granting that row authority;
            # raising rolls back this attempt without rewriting history or state.
            if not inserted and not ipo_evaluation_payload_matches(
                score_row,
                recommendation_row,
                score_values=score_values,
                recommendation_values=recommendation_values,
            ):
                # Not retryable: the unique index blocks inserting the correct
                # receipt, so only a model-version bump can resolve the mismatch.
                raise IpoReceiptDerivationChangedError(
                    "Stored IPO evaluation payload does not match current derived evidence. If scoring "
                    "output changed on purpose, bump SCREENER_MODEL_VERSION (backend/ipo/scoring/service.py)."
                )
            # Check the clock after insertion too: crossing eligibility must
            # roll back the complete outer transaction, including its savepoint.
            if publication_check is not None:
                publication_check()
            select_ipo_current_evaluation(
                session, issue_id, score_row.id, input_revision=expected_revision,
                verified_at=dt.datetime.now(dt.UTC),
            )
        return _evaluation_record(score_row, recommendation_row), inserted


def evaluate_issue(
    issue_id: int,
    score_input: IpoScoreInput,
    *,
    caution_flags: IpoCautionFlagReport | None = None,
    inputs_fingerprint: str | None = None,
    model_version: str = "ipo-001-v1",
    session_factory: SessionFactory = session_scope,
) -> IpoEvaluationRecord:
    """Compute and atomically persist one immutable score/verdict pair.

    Identical versioned fingerprints are idempotent at the database boundary:
    concurrent callers receive the winning immutable evaluation instead of an
    integrity error or a duplicate score.

    Beginner note:
        The unique index is the final concurrency guard. A read-before-write
        check alone could race; delegating the winner selection to the database
        guarantees one score/recommendation pair for one semantic snapshot.
    """
    evaluation, _inserted = _evaluate_issue_once(
        issue_id,
        score_input,
        caution_flags=caution_flags,
        inputs_fingerprint=inputs_fingerprint,
        model_version=model_version,
        session_factory=session_factory,
    )
    return evaluation


def get_evaluation(
    issue_id: int,
    score_id: int,
    *,
    session_factory: SessionFactory = session_scope,
) -> IpoEvaluationRecord | None:
    """Load one immutable score/recommendation pair by issue and score id."""
    with session_factory() as session:
        rows = get_ipo_evaluation_rows(session, issue_id, score_id)
        return _evaluation_record(*rows) if rows is not None else None


def list_evaluations(
    issue_id: int, *, session_factory: SessionFactory = session_scope
) -> list[IpoEvaluationRecord]:
    """List a known issue's append-only evaluation history newest-first."""
    with session_factory() as session:
        if get_ipo_issue(session, issue_id) is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        return [
            _evaluation_record(score, recommendation)
            for score, recommendation in list_ipo_evaluation_rows(session, issue_id)
        ]


def get_latest_evaluation(
    issue_id: int, *, session_factory: SessionFactory = session_scope
) -> IpoEvaluationRecord | None:
    """Return the newest complete evaluation record for one issue, if any.

    This is explicitly historical ordering, not the currently verified receipt.
    Actionable consumers must use ``get_current_evaluation`` from the scoring
    service, because returning to older semantic inputs may reselect older history.

    Beginner note:
        “Latest” is a display convenience, not an in-place update: every
        evaluation remains append-only, so earlier recommendations can still
        be audited against their own evidence fingerprints.
    """
    with session_factory() as session:
        if get_ipo_issue(session, issue_id) is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        rows = get_latest_ipo_evaluation_rows(session, issue_id)
        return _evaluation_record(*rows) if rows is not None else None


def get_latest_subscription(
    issue_id: int, *, session_factory: SessionFactory = session_scope
) -> IpoSubscriptionRecord | None:
    """Return only the newest demand snapshot for one issue, if any.

    Beginner note:
        Subscription demand changes during the offer window. Scoring uses one
        newest immutable snapshot instead of blending historical multiples.

        Official evidence outranks the IPO-011 web-sourced snapshot even when
        the web row was captured more recently. Recency alone would let an
        advisory reading shadow a filing: an exchange snapshot is stamped with
        its own publication time, so recording it after an evening scrape can
        legitimately give it the *earlier* timestamp. Preferring official
        evidence here makes "advisory never shadows official" true of the read
        itself rather than only of the write that created the row.
    """
    with session_factory() as session:
        if get_ipo_issue(session, issue_id) is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        row = get_latest_ipo_subscription(session, issue_id, official_only=True)
        if row is None:
            row = get_latest_ipo_subscription(session, issue_id)
        return _subscription_record(row) if row is not None else None


def get_latest_recommendation(
    issue_id: int, *, session_factory: SessionFactory = session_scope
) -> IpoRecommendationResult | None:
    """Return the newest historical recommendation, or ``None`` if unscored.

    Reads only the most recent evaluation pair (``LIMIT 1``) rather than loading
    the full append-only history. A missing issue still raises ``IpoNotFoundError``
    so callers can distinguish "no such issue" from "issue exists but unscored".
    It does not certify current freshness; use ``get_current_evaluation`` for
    actionable decisions.
    """
    with session_factory() as session:
        if get_ipo_issue(session, issue_id) is None:
            raise IpoNotFoundError(f"IPO issue {issue_id} was not found.")
        rows = get_latest_ipo_evaluation_rows(session, issue_id)
        return _evaluation_record(*rows).result if rows is not None else None


def delete_evaluation(
    issue_id: int,
    score_id: int,
    *,
    session_factory: SessionFactory = session_scope,
) -> bool:
    """Delete one immutable evaluation pair; direct edits remain unavailable."""
    with session_factory() as session:
        return delete_ipo_evaluation_row(session, issue_id, score_id)
