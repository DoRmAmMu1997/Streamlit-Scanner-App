"""Shared IPO scoring fixtures used by more than one test module.

Beginner note:
    Test modules used to import private helpers from ``test_ipo_scoring_service``
    directly, which coupled one test file to another's internals. Builders that
    several modules need live here instead; this file is not collected as tests
    because its name does not start with ``test_``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from decimal import Decimal
from pathlib import Path
from typing import Any

from backend.ipo.manual_extraction import (
    IpoAmountUnit,
    IpoManualExtractionData,
    IpoManualPeriodData,
    IpoPeerValuationData,
    IpoShareUnit,
)
from backend.ipo.models import (
    Confidence,
    IpoDocumentData,
    IpoDocumentParseStatus,
    IpoIssueData,
    IpoIssueType,
    IpoStatus,
)
from backend.ipo.repository import create_document, create_issue, submit_manual_extraction
from backend.storage.ipo_repository import update_ipo_document_cache_if_source_matches

AS_OF = dt.datetime(2026, 7, 13, 12, 0, tzinfo=dt.UTC)


def issue_data(**overrides: Any) -> IpoIssueData:
    """Build the reusable issue payload used by the scenarios below."""
    values: dict[str, Any] = {
        "company_name": "Example Ltd",
        "issue_type": IpoIssueType.MAINBOARD,
        "status": IpoStatus.RHP_FILED,
        "source_confidence": Confidence.HIGH,
        "price_band_low": Decimal("230"),
        "price_band_high": Decimal("242"),
    }
    values.update(overrides)
    return IpoIssueData(**values)


def profile_data(source_document_id: int) -> IpoManualExtractionData:
    """Build one complete healthy-company submission in crore INR."""
    periods = tuple(
        IpoManualPeriodData(
            period_end=dt.date(year, 3, 31),
            revenue=Decimal(str(100 * (year - 2022))),
            revenue_page=10,
            ebitda=Decimal(str(25 * (year - 2022))),
            ebitda_page=10,
            pat=Decimal(str(12 * (year - 2022))),
            pat_page=10,
            profit_before_tax=Decimal(str(15 * (year - 2022))),
            profit_before_tax_page=10,
            finance_cost=Decimal("2"),
            finance_cost_page=10,
        )
        for year in (2023, 2024, 2025)
    )
    return IpoManualExtractionData(
        source_document_id=source_document_id,
        financial_amount_unit=IpoAmountUnit.CRORE_INR,
        issue_amount_unit=IpoAmountUnit.CRORE_INR,
        equity_share_unit=IpoShareUnit.CRORE_SHARES,
        periods=periods,
        net_worth=Decimal("180"),
        net_worth_page=11,
        total_debt=Decimal("20"),
        total_debt_page=11,
        cash=Decimal("30"),
        cash_page=11,
        cash_flow_from_operations=Decimal("40"),
        cash_flow_from_operations_page=11,
        equity_shares=Decimal("1.8"),
        equity_shares_page=12,
        eps=Decimal("20"),
        eps_page=12,
        nav_book_value=Decimal("100"),
        nav_book_value_page=12,
        objects_of_issue="Capacity expansion and repayment of borrowings.",
        objects_of_issue_page=13,
        fresh_issue_amount=Decimal("300"),
        fresh_issue_amount_page=13,
        ofs_amount=Decimal("100"),
        ofs_amount_page=13,
        promoter_holding_pre_issue=Decimal("72"),
        promoter_holding_pre_issue_page=14,
        promoter_holding_post_issue=Decimal("58"),
        promoter_holding_post_issue_page=14,
        total_assets=Decimal("260"),
        total_assets_page=15,
        current_liabilities=Decimal("40"),
        current_liabilities_page=15,
        post_issue_equity_shares=Decimal("2"),
        post_issue_equity_shares_page=15,
        peers=(
            IpoPeerValuationData(
                company_name="Peer One Ltd",
                source_page=16,
                metrics={"pe": Decimal("25")},
            ),
        ),
    )


def scored_issue(file_session_factory, data_dir: Path):
    """Create an issue with a verified cached RHP and one manual revision."""
    issue = create_issue(issue_data(), session_factory=file_session_factory)
    document = create_document(
        issue.id,
        IpoDocumentData(
            document_type="rhp",
            document_url="https://www.sebi.gov.in/filings/example-rhp.html",
            source_confidence=Confidence.HIGH,
        ),
        session_factory=file_session_factory,
    )
    pdf_bytes = b"%PDF-1.7\nscoring service fixture\n%%EOF"
    digest = hashlib.sha256(pdf_bytes).hexdigest()
    absolute_path = data_dir / "ipo" / "documents" / f"{digest}.pdf"
    absolute_path.parent.mkdir(parents=True)
    absolute_path.write_bytes(pdf_bytes)
    with file_session_factory() as session:
        assert update_ipo_document_cache_if_source_matches(
            session,
            issue.id,
            document.id,
            expected_document_url=document.document_url,
            expected_document_type=document.document_type,
            values={
                "content_sha256": digest,
                "downloaded_at": dt.datetime(2026, 7, 1, 8, tzinfo=dt.UTC),
                "file_path": f"ipo/documents/{digest}.pdf",
                "page_count": None,
                "parse_status": IpoDocumentParseStatus.PENDING.value,
            },
        )
    submit_manual_extraction(
        issue.id,
        profile_data(document.id),
        entered_by_email="admin@example.com",
        data_dir=data_dir,
        session_factory=file_session_factory,
    )
    return issue
