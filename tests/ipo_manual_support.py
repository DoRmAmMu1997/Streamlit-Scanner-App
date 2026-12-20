"""Shared IPO manual-extraction fixtures used by more than one test module.

Beginner note:
    ``test_app_ipo_manual_page`` used to import the private ``_payload`` helper
    from ``test_ipo_manual_repository``, coupling one test module to another's
    internals. Builders that several modules need live here instead; this file
    is not collected as tests because its name does not start with ``test_``.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from backend.ipo.manual_extraction import (
    IpoAmountUnit,
    IpoManualExtractionData,
    IpoManualPeriodData,
    IpoPeerMetric,
    IpoPeerValuationData,
    IpoShareUnit,
)


def manual_payload(*, source_document_id: int, net_worth: str = "80") -> IpoManualExtractionData:
    """Build one complete revision suitable for repository scenarios.

    Beginner note:
        Repository tests focus on transactions and provenance, so this helper keeps
        the domain payload valid and lets each scenario vary only the source row or
        business fact it needs to exercise.
    """
    periods = tuple(
        IpoManualPeriodData(
            period_end=dt.date(year, 3, 31),
            revenue=Decimal(str(100 + year - 2023)),
            revenue_page=100 + year - 2023,
            ebitda=Decimal("20"),
            ebitda_page=110 + year - 2023,
            pat=Decimal("10"),
            pat_page=120 + year - 2023,
            profit_before_tax=Decimal("12"),
            profit_before_tax_page=123 + year - 2023,
            finance_cost=Decimal("2"),
            finance_cost_page=126 + year - 2023,
        )
        for year in (2023, 2024, 2025)
    )
    return IpoManualExtractionData(
        source_document_id=source_document_id,
        financial_amount_unit=IpoAmountUnit.CRORE_INR,
        issue_amount_unit=IpoAmountUnit.CRORE_INR,
        equity_share_unit=IpoShareUnit.LAKH_SHARES,
        periods=periods,
        net_worth=Decimal(net_worth),
        net_worth_page=130,
        total_debt=Decimal("12"),
        total_debt_page=131,
        cash=Decimal("5"),
        cash_page=132,
        cash_flow_from_operations=Decimal("14"),
        cash_flow_from_operations_page=133,
        equity_shares=Decimal("50"),
        equity_shares_page=134,
        eps=Decimal("2.50"),
        eps_page=135,
        nav_book_value=Decimal("18.75"),
        nav_book_value_page=136,
        objects_of_issue="Build a plant and repay borrowings.",
        objects_of_issue_page=137,
        fresh_issue_amount=Decimal("300"),
        fresh_issue_amount_page=138,
        ofs_amount=Decimal("0"),
        ofs_amount_page=139,
        promoter_holding_pre_issue=Decimal("75.25"),
        promoter_holding_pre_issue_page=140,
        promoter_holding_post_issue=Decimal("56.44"),
        promoter_holding_post_issue_page=141,
        total_assets=Decimal("150"),
        total_assets_page=142,
        current_liabilities=Decimal("45"),
        current_liabilities_page=143,
        post_issue_equity_shares=Decimal("60"),
        post_issue_equity_shares_page=144,
        peers=(
            IpoPeerValuationData(
                company_name="Peer One Ltd",
                source_page=210,
                metrics={
                    IpoPeerMetric.EPS: Decimal("8.25"),
                    IpoPeerMetric.PE: Decimal("21.40"),
                },
            ),
        ),
    )
