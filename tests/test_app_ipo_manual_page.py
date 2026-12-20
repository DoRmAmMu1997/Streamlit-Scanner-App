"""Tests for the IPO-004 administrator manual-extraction page.

Beginner note:
Streamlit reruns a page after every interaction, so the renderer is kept thin
and delegates conversion to pure helpers. These tests can therefore prove the
security guard and exact form-to-domain conversion without launching a browser
or writing to the real application database.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import sys
from collections.abc import Iterator
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pandas as pd
import pytest

from backend.auth.roles import Role
from backend.auth.session import AuthenticatedUser
from backend.ipo.approval import IpoManualEditContext
from backend.ipo.manual_extraction import IpoAmountUnit, IpoPeerMetric, IpoShareUnit
from backend.ipo.models import (
    Confidence,
    IpoDocumentParseStatus,
    IpoExtractionProposalRecord,
    IpoExtractionProposalStatus,
    IpoValidationError,
)
from ui import ipo_manual_page

ADMIN = AuthenticatedUser("admin@example.com", "Admin", role=Role.ADMIN)


def _draft_context(document_id: int, *, revision: int = 0, profile: Any = None) -> IpoManualEditContext:
    """Build detached authority fields without opening application storage.

    Args:
        document_id: Source whose identity the simulated form selects.
        revision: Captured manual generation, independent of source identity.
        profile: Optional captured prior evidence used only as a seed.

    Returns:
        Context with the complete source-binding fields read by the UI helper.

    Beginner note:
        Database ownership and revision races have real-repository regressions.
        These tests isolate browser-session transitions and deliberately never
        fall back to the configured application database.
    """
    digest = f"{document_id:064x}"
    return IpoManualEditContext(
        issue=cast(Any, SimpleNamespace(id=7)),
        document=cast(Any, SimpleNamespace(
            id=document_id, issue_id=7, document_type="rhp",
            document_url=f"https://www.sebi.gov.in/filings/{document_id}.pdf",
            filing_date=dt.date(2026, 1, document_id), content_sha256=digest,
            file_path=f"ipo/documents/{digest}.pdf", parse_status=IpoDocumentParseStatus.PENDING,
        )),
        manual_revision=revision, latest_profile=profile,
    )


def test_manual_draft_source_switch_clears_old_fields_without_losing_selection() -> None:
    """A-B-A must create a fresh draft instead of reviving A's unsaved widget values.

    Beginner note:
        Issue-only keys previously reused facts and pages for a different PDF.
        The source-bound namespace must change on every switch, and cleanup
        must remove only its own fields while retaining useful source selection.
    """
    assert hasattr(ipo_manual_page, "_manual_draft")
    state: dict[str, Any] = {"ipo_7_source_document": "selected source", "other_page": "keep"}
    first = ipo_manual_page._manual_draft(_draft_context(1), state=state)
    value_key = ipo_manual_page._widget_key(first.form_key, "net_worth")
    page_key = ipo_manual_page._widget_key(first.form_key, "net_worth_page")
    state[value_key], state[page_key] = "999", 9
    second = ipo_manual_page._manual_draft(_draft_context(2), state=state)
    returned = ipo_manual_page._manual_draft(_draft_context(1), state=state)
    assert len({first.form_key, second.form_key, returned.form_key}) == 3
    assert value_key not in state and page_key not in state
    assert second.seed is None and returned.seed is None
    assert state["ipo_7_source_document"] == "selected source"
    assert state["other_page"] == "keep"


def test_manual_draft_keeps_loaded_baseline_until_explicit_reload() -> None:
    """A rerun must not give stale typed values a newer baseline behind the user's back.

    Beginner note:
        Another administrator may save while the form is open. Keep the old
        draft and baseline so the backend rejects stale submission; only an
        explicit reload replaces it with a fresh context and widget namespace.
    """
    assert hasattr(ipo_manual_page, "_manual_draft")
    state: dict[str, Any] = {}
    original = ipo_manual_page._manual_draft(_draft_context(1, revision=1), state=state)
    newer = _draft_context(1, revision=2)
    assert ipo_manual_page._manual_draft(newer, state=state) is original
    assert original.context.manual_revision == 1
    reloaded = ipo_manual_page._manual_draft(newer, state=state, reload=True)
    assert reloaded.context.manual_revision == 2
    assert reloaded.form_key != original.form_key


def test_copy_action_is_explicit_and_cannot_silently_refresh_the_baseline() -> None:
    """Copying supplies values only and preserves the draft's original authority context.

    Beginner note:
        The captured previous record belongs to source A. Selecting B starts
        blank; only an explicit copy creates a seed, marks citations for fresh
        verification and clears B's old widgets. A newer supplied context cannot
        quietly bless that old draft as current.
    """
    assert hasattr(ipo_manual_page, "_manual_draft")
    previous: Any = SimpleNamespace(
        source_document_id=1, source_content_sha256=f"{1:064x}",
        source_document_url="https://www.sebi.gov.in/filings/1.pdf",
    )
    state: dict[str, Any] = {}
    original = ipo_manual_page._manual_draft(_draft_context(2, revision=1, profile=previous), state=state)
    assert original.seed is None and original.copied is False
    copied = ipo_manual_page._manual_draft(
        _draft_context(2, revision=2), state=state, copy_previous=True,
    )
    assert copied.seed is previous and copied.copied is True
    assert copied.context is original.context
    assert copied.context.manual_revision == 1
    assert copied.form_key != original.form_key


def _manual_entry_test_app() -> None:
    """Run the actual entry renderer in Streamlit's isolated script harness.

    Beginner note:
        Imports live inside the function because AppTest executes its source as
        a new script. Repository facades are replaced by offline test snapshots.
    """
    from types import SimpleNamespace

    from backend.auth.roles import Role
    from backend.auth.session import AuthenticatedUser
    from ui import ipo_manual_page

    ipo_manual_page._render_entry_workflow(
        AuthenticatedUser("admin@example.com", "Admin", role=Role.ADMIN),
        [SimpleNamespace(id=7, company_name="Fixture Ltd")],
    )


def _install_entry_contexts(monkeypatch: pytest.MonkeyPatch, contexts: dict[int, IpoManualEditContext]) -> None:
    """Replace entry-page reads with controlled snapshots and no database access.

    Args:
        monkeypatch: Fixture that restores the real facades after the test.
        contexts: Mutable source snapshots; replacing one simulates another save.

    Returns:
        None. Installs only the four read/display seams used by these scenarios.

    Beginner note:
        Real widgets, state cleanup and form disabling remain active. Stubbing
        the reads prevents a UI test from accidentally opening application storage.
    """
    monkeypatch.setattr(ipo_manual_page, "list_documents", lambda _id: [item.document for item in contexts.values()])
    monkeypatch.setattr(ipo_manual_page, "get_latest_manual_profile", lambda _id: None)
    monkeypatch.setattr(ipo_manual_page, "load_manual_edit_context", lambda _issue, document: contexts[document])
    monkeypatch.setattr(ipo_manual_page, "_render_latest_and_history", lambda *_args: None)


@pytest.fixture
def _preserve_spawn_main() -> Iterator[None]:
    """Restore pytest's process entry module after Streamlit's script harness.

    Yields:
        None while a test runs real Streamlit script reruns.

    Beginner note:
        AppTest replaces sys.modules['__main__'] with its generated script.
        Without restoration, later spawned PDF workers try to execute that
        temporary script without AppTest's injected arguments and crash. Restore
        the original entry module even when a widget assertion fails.
    """
    original_main = sys.modules["__main__"]
    try:
        yield
    finally:
        sys.modules["__main__"] = original_main


@pytest.mark.usefixtures("_preserve_spawn_main")
def test_real_manual_widgets_reset_on_a_b_a_source_switch(monkeypatch) -> None:
    """Exercise actual reruns so source switching cannot relabel stale widget state.

    Beginner note:
        Comparing key strings alone cannot prove Streamlit drops old values.
        Type an amount and page into A, select B and return to A; both new forms
        must show empty source-bound fields while retaining the source selector.
        An incomplete submit sends those fields through AppTest's form protocol
        without persisting evidence. Assert the dirty state first so a discarded
        test input cannot make the later empty-field checks pass vacuously.
    """
    from streamlit.testing.v1 import AppTest

    _install_entry_contexts(monkeypatch, {1: _draft_context(1), 2: _draft_context(2)})

    def forbidden_save(*_args, **_kwargs):
        """Keep the source-switch regression entirely outside persistence.

        Raises:
            AssertionError: An incomplete fixture unexpectedly reaches storage.

        Beginner note:
            Only form widget state should be committed to the test runner. The
            missing units must prevent an application evidence write.
        """
        raise AssertionError("Incomplete source-switch form reached persistence")

    monkeypatch.setattr(ipo_manual_page, "submit_manual_extraction", forbidden_save)
    app = AppTest.from_function(_manual_entry_test_app, default_timeout=15).run()
    assert not app.exception
    next(widget for widget in app.text_input if widget.label == "Net worth").set_value("999")
    next(widget for widget in app.number_input if widget.label == "Net worth page").set_value(9)
    next(widget for widget in app.button if widget.label == "Save immutable revision").click().run()
    assert not app.exception
    assert any("Select the reported" in error.value for error in app.error)
    assert next(widget for widget in app.text_input if widget.label == "Net worth").value == "999"
    assert next(widget for widget in app.number_input if widget.label == "Net worth page").value == 9
    for index in (1, 0):
        next(widget for widget in app.selectbox if widget.label == "Cached source document").select_index(index).run()
        assert not app.exception
        assert next(widget for widget in app.text_input if widget.label == "Net worth").value == ""
        assert next(widget for widget in app.number_input if widget.label == "Net worth page").value is None
        assert next(widget for widget in app.selectbox if widget.label == "Financial statement unit").value is None


@pytest.mark.usefixtures("_preserve_spawn_main")
def test_real_manual_form_retains_stale_input_until_explicit_reload(monkeypatch) -> None:
    """External saves disable stale submission without silently replacing the draft.

    Beginner note:
        The administrator can inspect their typed value after a concurrent save.
        Explicit reload clears it and advances the loaded baseline; backend
        revision checks still protect the later race between rendering and saving.
        AppTest now batches form edits until its submit button is clicked, just
        like the browser sends form data. A deliberately invalid submission
        records the entered value without saving evidence. Browser checks cover
        the separate, not-yet-submitted client buffer that AppTest does not model.
    """
    from streamlit.testing.v1 import AppTest

    contexts = {1: _draft_context(1)}
    _install_entry_contexts(monkeypatch, contexts)

    def forbidden_save(*_args, **_kwargs):
        """Refuse persistence while exercising the real form submission protocol.

        Raises:
            AssertionError: The incomplete form unexpectedly reaches storage.

        Beginner note:
            Empty required unit selections make this an unsaved draft. The test
            must not accidentally commit evidence just to initialize widget state.
        """
        raise AssertionError("Incomplete form reached manual persistence")

    monkeypatch.setattr(ipo_manual_page, "submit_manual_extraction", forbidden_save)
    app = AppTest.from_function(_manual_entry_test_app, default_timeout=15).run()
    next(widget for widget in app.text_input if widget.label == "Net worth").set_value("999")
    next(widget for widget in app.button if widget.label == "Save immutable revision").click().run()
    assert not app.exception
    assert any("Select the reported" in error.value for error in app.error)
    assert next(widget for widget in app.text_input if widget.label == "Net worth").value == "999"
    contexts[1] = _draft_context(1, revision=1)
    app.run()
    assert not app.exception
    assert next(widget for widget in app.text_input if widget.label == "Net worth").value == "999"
    assert app.session_state["ipo_manual_edit_draft"].context.manual_revision == 0
    assert next(widget for widget in app.button if widget.label == "Save immutable revision").disabled
    next(widget for widget in app.button if widget.label == "Reload latest evidence").click().run()
    assert not app.exception
    assert app.session_state["ipo_manual_edit_draft"].context.manual_revision == 1
    assert next(widget for widget in app.text_input if widget.label == "Net worth").value == ""
    assert not any("Newer evidence" in warning.value for warning in app.warning)


def test_widget_keys_are_scoped_to_the_selected_issue() -> None:
    """Switching IPOs must give Streamlit a fresh, issue-specific widget state.

    Beginner note:
    Streamlit remembers widget values by key. If two IPOs shared a key, values
    typed for the first company could appear in the second company's form and
    make accidental cross-company entry much easier.
    """
    assert ipo_manual_page._widget_key(7, "net_worth") == "ipo_7_net_worth"
    assert ipo_manual_page._widget_key(8, "net_worth") != ipo_manual_page._widget_key(
        7, "net_worth"
    )


class _FakeStreamlit:
    """Capture the small Streamlit surface used before the entry form renders."""

    def __init__(self) -> None:
        """Prepare message lists that assertions can inspect."""
        self.errors: list[str] = []
        self.infos: list[str] = []
        self.captions: list[str] = []
        self.markdowns: list[str] = []
        self.markdown_capable_kwargs: list[dict[str, Any]] = []

    def subheader(self, *_args, **_kwargs) -> None:
        """Accept the page heading without rendering a real browser widget."""

    def markdown(self, text, **_kwargs) -> None:
        """Record Markdown bodies without rendering a real browser widget."""
        self.markdowns.append(str(text))
        self.markdown_capable_kwargs.append(dict(_kwargs))

    def caption(self, text, **_kwargs) -> None:
        """Record explanatory copy so review-queue states are assertable."""
        self.captions.append(str(text))
        self.markdown_capable_kwargs.append(dict(_kwargs))

    def error(self, text, **_kwargs) -> None:
        """Record one user-facing error."""
        self.errors.append(str(text))
        self.markdown_capable_kwargs.append(dict(_kwargs))

    def info(self, text, **_kwargs) -> None:
        """Record one user-facing informational message."""
        self.infos.append(str(text))
        self.markdown_capable_kwargs.append(dict(_kwargs))


def test_manual_page_rejects_non_admin_before_reading_data(monkeypatch) -> None:
    """Defense in depth must stop analysts even if routing is bypassed."""
    fake_st = _FakeStreamlit()
    monkeypatch.setattr(ipo_manual_page, "st", fake_st)
    monkeypatch.setattr(
        ipo_manual_page,
        "list_issues",
        lambda: (_ for _ in ()).throw(AssertionError("must not query")),
    )

    ipo_manual_page._render_ipo_manual_page(
        AuthenticatedUser("analyst@example.com", role=Role.ANALYST)
    )

    assert fake_st.errors == ["Admin access is required to enter IPO evidence."]


def test_manual_page_explains_when_no_ipo_issue_exists(monkeypatch) -> None:
    """An empty database should produce an actionable state instead of a crash."""
    fake_st = _FakeStreamlit()
    monkeypatch.setattr(ipo_manual_page, "st", fake_st)
    monkeypatch.setattr(ipo_manual_page, "list_issues", list)
    monkeypatch.setattr(
        ipo_manual_page, "list_extraction_proposals", lambda **_kwargs: []
    )

    ipo_manual_page._render_ipo_manual_page(ADMIN)

    assert fake_st.errors == []
    assert any("ingestion" in message.lower() for message in fake_st.infos)
    assert any("no pending" in caption.lower() for caption in fake_st.captions)


def test_peer_rows_convert_only_complete_dynamic_editor_rows() -> None:
    """Blank editor rows are ignored while entered decimals retain precision."""
    peers = ipo_manual_page._peer_rows_to_domain(
        [
            {
                "company_name": "Peer One Ltd",
                "source_page": 210,
                "eps": "8.2500",
                "pe": "21.40",
                "nav_book_value": "",
                "ronw": None,
                "ev_ebitda": "",
                "price_sales": "",
            },
            {"company_name": "", "source_page": None},
        ]
    )

    assert len(peers) == 1
    assert peers[0].metrics == {
        IpoPeerMetric.EPS: Decimal("8.2500"),
        IpoPeerMetric.PE: Decimal("21.4000"),
    }


def test_peer_rows_reject_partial_rows_instead_of_silently_dropping_them() -> None:
    """A named peer without a page or metric must surface a validation error."""
    with pytest.raises(IpoValidationError):
        ipo_manual_page._peer_rows_to_domain(
            [{"company_name": "Peer One Ltd", "source_page": None, "pe": ""}]
        )


def test_period_builder_preserves_explicit_dates_values_and_pages() -> None:
    """The UI adapter should create the same exact three-period domain contract.

    Beginner note:
        This test checks values and citations together because preserving a number
        while shifting its page would still produce a valid-looking but unauditable
        extraction record.
    """
    periods = ipo_manual_page._period_rows_to_domain(
        [
            {
                "period_end": dt.date(year, 3, 31),
                "revenue": str(year),
                "revenue_page": 10,
                "ebitda": "20.5",
                "ebitda_page": 11,
                "pat": "10.25",
                "pat_page": 12,
                "profit_before_tax": "13.25",
                "profit_before_tax_page": 13,
                "finance_cost": "1.5",
                "finance_cost_page": 14,
            }
            for year in (2023, 2024, 2025)
        ]
    )

    assert periods[0].period_end == dt.date(2023, 3, 31)
    assert periods[0].revenue == Decimal("2023.0000")
    assert periods[0].profit_before_tax == Decimal("13.2500")
    assert periods[0].finance_cost == Decimal("1.5000")


def test_form_mapping_builds_complete_domain_payload_without_actor_fields() -> None:
    """The UI adapter must not accept an entered-by identity from browser data.

    Beginner note:
        The browser controls every mapping value supplied here. Proving that the
        resulting DTO has no actor field protects the rule that identity comes only
        from the authenticated server session in the repository call.
    """
    values = {
        "net_worth": "80",
        "net_worth_page": 130,
        "total_debt": "12",
        "total_debt_page": 131,
        "cash": "5",
        "cash_page": 132,
        "cash_flow_from_operations": "14",
        "cash_flow_from_operations_page": 133,
        "equity_shares": "50",
        "equity_shares_page": 134,
        "eps": "2.5",
        "eps_page": 135,
        "nav_book_value": "18.75",
        "nav_book_value_page": 136,
        "objects_of_issue": "Build a plant and repay debt.",
        "objects_of_issue_page": 137,
        "fresh_issue_amount": "300",
        "fresh_issue_amount_page": 138,
        "ofs_amount": "0",
        "ofs_amount_page": 139,
        "promoter_holding_pre_issue": "75.25",
        "promoter_holding_pre_issue_page": 140,
        "promoter_holding_post_issue": "56.44",
        "promoter_holding_post_issue_page": 141,
        "total_assets": "150",
        "total_assets_page": 142,
        "current_liabilities": "45",
        "current_liabilities_page": 143,
        "post_issue_equity_shares": "60",
        "post_issue_equity_shares_page": 144,
    }
    period_rows = [
        {
            "period_end": dt.date(year, 3, 31),
            "revenue": "100",
            "revenue_page": 100,
            "ebitda": "20",
            "ebitda_page": 101,
            "pat": "10",
            "pat_page": 102,
            "profit_before_tax": "12",
            "profit_before_tax_page": 103,
            "finance_cost": "2",
            "finance_cost_page": 104,
        }
        for year in (2023, 2024, 2025)
    ]

    payload = ipo_manual_page._build_payload(
        source_document_id=7,
        financial_amount_unit=IpoAmountUnit.CRORE_INR,
        issue_amount_unit=IpoAmountUnit.CRORE_INR,
        equity_share_unit=IpoShareUnit.LAKH_SHARES,
        period_rows=period_rows,
        scalar_values=values,
        peer_rows=[{"company_name": "Peer Ltd", "source_page": 210, "pe": "20"}],
    )

    assert payload.source_document_id == 7
    assert payload.net_worth == Decimal("80.0000")
    assert payload.periods[2].period_end == dt.date(2025, 3, 31)
    assert payload.periods[2].profit_before_tax == Decimal("12.0000")
    assert payload.total_assets == Decimal("150.0000")
    assert payload.post_issue_equity_shares == Decimal("60.0000")
    assert not hasattr(payload, "entered_by_email")


class _PeerEditorFakeStreamlit:
    """Capture the DataFrame the peer grid hands to ``st.data_editor``.

    Beginner note:
    ``st.data_editor`` only renders columns that already exist in the DataFrame it
    receives; ``column_config`` for a missing column is silently ignored. This fake
    records that frame so a test can prove the metric columns are present even before
    any peer data exists, without launching a browser.
    """

    class _ColumnConfig:
        """Stand in for the ``st.column_config`` factory the grid calls."""

        def TextColumn(self, *_args, **_kwargs) -> None:
            """Accept a text-column spec without building a real widget config."""

        def NumberColumn(self, *_args, **_kwargs) -> None:
            """Accept a number-column spec without building a real widget config."""

    def __init__(self) -> None:
        """Prepare the capture slot and the column-config factory."""
        self.captured_frame: pd.DataFrame | None = None
        self.column_config = self._ColumnConfig()

    def markdown(self, *_args, **_kwargs) -> None:
        """Accept section headings without rendering a real browser widget."""

    def data_editor(self, dataframe, **_kwargs):
        """Record the incoming frame and echo it back like the real editor."""
        self.captured_frame = dataframe
        return dataframe


def test_peer_editor_seeds_every_metric_column_on_a_fresh_form(monkeypatch) -> None:
    """A first-time IPO entry must still expose all six peer-metric columns.

    Beginner note:
    Regression guard for a silent-drop defect: Streamlit ignores ``column_config``
    for columns absent from the DataFrame, so the grid must seed them itself. Without
    this the admin could never enter a peer metric for a brand-new IPO, and the
    domain (which requires at least one metric per peer) would reject every save.
    """
    fake_st = _PeerEditorFakeStreamlit()
    monkeypatch.setattr(ipo_manual_page, "st", fake_st)

    ipo_manual_page._render_peer_controls(5, None)

    assert fake_st.captured_frame is not None
    assert list(fake_st.captured_frame.columns) == [
        "company_name",
        "source_page",
        *[metric.value for metric in IpoPeerMetric],
    ]


def test_peer_rows_skip_blank_spare_row_with_nan_source_page() -> None:
    """A pandas ``NaN`` in the untouched spare row must not fail the whole form.

    Beginner note:
    ``st.data_editor`` returns ``float('nan')`` for an empty numeric cell, so the
    trailing spare row an admin never touched must be skipped rather than rejected as
    a nameless partial peer.
    """
    peers = ipo_manual_page._peer_rows_to_domain(
        [
            {"company_name": "Peer One Ltd", "source_page": 210, "pe": "20"},
            {"company_name": "", "source_page": float("nan"), "eps": ""},
        ]
    )

    assert len(peers) == 1
    assert peers[0].company_name == "Peer One Ltd"


def test_peer_rows_reject_named_row_even_with_nan_source_page() -> None:
    """A named peer whose page is a pandas ``NaN`` still surfaces a validation error."""
    with pytest.raises(IpoValidationError):
        ipo_manual_page._peer_rows_to_domain(
            [{"company_name": "Peer One Ltd", "source_page": float("nan"), "pe": "20"}]
        )


def _proposal_record(**overrides: Any) -> IpoExtractionProposalRecord:
    """Build one detached pending proposal for review-section smoke tests."""
    values: dict[str, Any] = {
        "id": 9,
        "issue_id": 1,
        "document_id": 3,
        "company_name": "Example Ltd",
        "document_url": "https://www.sebi.gov.in/filings/example-rhp.html",
        "status": IpoExtractionProposalStatus.PENDING,
        "payload": {"net_worth": "90", "net_worth_page": 2},
        "confidence": Confidence.MEDIUM,
        "needs_review_reasons": ("Could not independently verify total_debt (page 2).",),
        "model_version": "ipo-010-extractor-v1",
        "agent_model": "claude-sonnet-4-6",
        "source_content_sha256": "a" * 64,
        "page_count": 3,
        "created_at": dt.datetime(2026, 7, 13, 9, 0, tzinfo=dt.UTC),
        "reviewed_by_email": None,
        "reviewed_at": None,
        "review_note": None,
        "manual_extraction_id": None,
    }
    values.update(overrides)
    return IpoExtractionProposalRecord(**values)


class _ReviewFakeStreamlit(_FakeStreamlit):
    """Extend the message-capturing fake with the review-queue widget surface."""

    def __init__(self, *, button_clicks: dict[str, bool] | None = None) -> None:
        """Record which keyed buttons the scenario pretends were clicked."""
        super().__init__()
        self.button_clicks = button_clicks or {}
        self.warnings: list[str] = []
        self.successes: list[str] = []
        self.json_payloads: list[Any] = []
        self.text_inputs: dict[str, str] = {}
        self.selectbox_options: list[tuple[str, ...]] = []
        self.expander_labels: list[str] = []

    def selectbox(self, _label, options, **_kwargs):
        """Return the first option like a freshly rendered selectbox."""
        captured_options = tuple(str(option) for option in options)
        self.selectbox_options.append(captured_options)
        self.markdown_capable_kwargs.append(dict(_kwargs))
        return next(iter(options))

    def warning(self, text, **_kwargs) -> None:
        """Record verifier notes shown to the reviewer."""
        self.warnings.append(str(text))
        self.markdown_capable_kwargs.append(dict(_kwargs))

    def success(self, text, **_kwargs) -> None:
        """Record one success confirmation."""
        self.successes.append(str(text))
        self.markdown_capable_kwargs.append(dict(_kwargs))

    def json(self, payload, **_kwargs) -> None:
        """Record the payload the reviewer inspected."""
        self.json_payloads.append(payload)

    def expander(self, label, **_kwargs):
        """Provide the context manager shape of a real expander."""
        self.expander_labels.append(str(label))
        self.markdown_capable_kwargs.append(dict(_kwargs))
        return contextlib.nullcontext()

    def columns(self, count: int):
        """Provide context-manager columns like the real layout helper."""
        return [contextlib.nullcontext() for _ in range(count)]

    def button(self, _label, *, key: str, **_kwargs) -> bool:
        """Report a click only for keys the scenario armed."""
        return self.button_clicks.get(key, False)

    def text_input(self, _label, *, key: str, **_kwargs) -> str:
        """Return the canned rejection reason for this widget key."""
        return self.text_inputs.get(key, "")


def test_review_section_approves_with_the_reviewer_identity(monkeypatch) -> None:
    """Approve must call the repository with the signed-in admin as attestor."""
    proposal = _proposal_record(baseline_manual_revision=0)
    fake_st = _ReviewFakeStreamlit(
        button_clicks={f"ipo_proposal_approve_{proposal.id}": True}
    )
    approvals: list[dict[str, Any]] = []

    def _approve(proposal_id: int, **kwargs: Any) -> SimpleNamespace:
        """Record the approval call and hand back a revision-like object."""
        approvals.append({"proposal_id": proposal_id, **kwargs})
        return SimpleNamespace(id=42)

    monkeypatch.setattr(ipo_manual_page, "st", fake_st)
    monkeypatch.setattr(
        ipo_manual_page, "list_extraction_proposals", lambda **_kwargs: [proposal]
    )
    monkeypatch.setattr(ipo_manual_page, "approve_extraction_proposal", _approve)

    context = _draft_context(3)
    monkeypatch.setattr(ipo_manual_page, "load_manual_edit_context", lambda *_args: context)
    monkeypatch.setattr(ipo_manual_page, "list_documents", lambda *_args: [context.document])
    monkeypatch.setattr(ipo_manual_page, "required_authority_acknowledgements", lambda *_args: ())
    ipo_manual_page._render_proposal_review(ADMIN)

    assert approvals[0]["proposal_id"] == proposal.id
    assert approvals[0]["reviewed_by_email"] == "admin@example.com"
    assert approvals[0]["acknowledged_authority"] == ()
    assert any("revision #42" in message for message in fake_st.successes)
    assert any("total\\_debt" in warning for warning in fake_st.warnings)
    assert fake_st.json_payloads == [dict(proposal.payload)]


def test_review_section_passes_back_exactly_the_decisions_it_showed(monkeypatch) -> None:
    """The page must render the backend's decisions and return their tokens.

    Beginner note:
        The page used to re-derive the authority policy itself and pass a bare
        "accept" boolean. Rendering the backend's decision list keeps the two
        from drifting, and passing tokens binds the click to what was shown.
    """
    from backend.ipo.approval import IpoAuthorityDecision

    class _CheckingFake(_ReviewFakeStreamlit):
        """Review fake whose acknowledgement checkbox is ticked.

        Beginner note:
            The base fake has no checkbox because earlier scenarios never
            needed an authority decision; this one models a reviewer accepting.
        """

        def checkbox(self, _label, *, key: str, **_kwargs) -> bool:
            """Model the reviewer ticking the acknowledgement."""
            return True

    proposal = _proposal_record(baseline_manual_revision=0)
    fake_st = _CheckingFake(button_clicks={f"ipo_proposal_approve_{proposal.id}": True})
    approvals: list[dict[str, Any]] = []
    decisions = (
        IpoAuthorityDecision("changed_issue_terms:price_band_high:242->244", "The recorded cap would change."),
        IpoAuthorityDecision("noncurrent_source:proposal_document=1:current=2", "Document #1 is not current."),
    )
    monkeypatch.setattr(ipo_manual_page, "st", fake_st)
    monkeypatch.setattr(ipo_manual_page, "list_extraction_proposals", lambda **_kwargs: [proposal])
    monkeypatch.setattr(ipo_manual_page, "load_manual_edit_context", lambda *_args: _draft_context(3))
    monkeypatch.setattr(ipo_manual_page, "required_authority_acknowledgements", lambda *_args: decisions)
    def _approve(proposal_id: int, **kwargs: Any) -> SimpleNamespace:
        """Record the approval keyword arguments and return a revision-like object."""
        approvals.append(kwargs)
        return SimpleNamespace(id=7)

    monkeypatch.setattr(ipo_manual_page, "approve_extraction_proposal", _approve)

    ipo_manual_page._render_proposal_review(ADMIN)

    assert approvals[0]["acknowledged_authority"] == tuple(decision.token for decision in decisions)
    assert any("chronology" in warning for warning in fake_st.warnings), fake_st.warnings


def test_review_section_neutralizes_untrusted_markdown_at_widget_sinks(
    monkeypatch,
) -> None:
    """Proposal labels, source details, and verifier notes cannot load images."""
    hostile = "Bad ![tracker](https://evil.invalid/pixel) **value**"
    proposal = _proposal_record(
        company_name=hostile,
        document_url=hostile,
        needs_review_reasons=(hostile,),
        model_version=hostile,
        agent_model=hostile,
        payload={"objects_of_issue": hostile},
    )
    fake_st = _ReviewFakeStreamlit()
    monkeypatch.setattr(ipo_manual_page, "st", fake_st)
    monkeypatch.setattr(
        ipo_manual_page, "list_extraction_proposals", lambda **_kwargs: [proposal]
    )

    ipo_manual_page._render_proposal_review(ADMIN)

    rendered = " ".join(
        (
            *fake_st.selectbox_options[0],
            *fake_st.captions,
            *fake_st.warnings,
            *fake_st.expander_labels,
        )
    )
    assert "![" not in rendered
    assert "](" not in rendered
    assert "**value**" not in rendered
    assert all(
        kwargs.get("unsafe_allow_html") is not True
        for kwargs in fake_st.markdown_capable_kwargs
    )
    # Structured JSON remains structured; it is not converted to a Markdown body.
    assert fake_st.json_payloads == [dict(proposal.payload)]


def test_issue_selector_neutralizes_untrusted_company_name(monkeypatch) -> None:
    """A persisted issuer name cannot become active Markdown in an option."""
    hostile = "Bad ![tracker](https://evil.invalid/pixel) **issuer**"
    fake_st = _ReviewFakeStreamlit()
    monkeypatch.setattr(ipo_manual_page, "st", fake_st)
    monkeypatch.setattr(ipo_manual_page, "list_documents", lambda _issue_id: [])

    ipo_manual_page._render_entry_workflow(
        ADMIN,
        [SimpleNamespace(id=7, company_name=hostile)],
    )

    rendered = " ".join(fake_st.selectbox_options[0])
    assert "![" not in rendered
    assert "](" not in rendered
    assert "**issuer**" not in rendered


def test_review_section_rejects_with_the_typed_reason(monkeypatch) -> None:
    """Reject must pass the typed reason through to the repository."""
    proposal = _proposal_record()
    fake_st = _ReviewFakeStreamlit(
        button_clicks={f"ipo_proposal_reject_{proposal.id}": True}
    )
    fake_st.text_inputs[f"ipo_proposal_reject_reason_{proposal.id}"] = (
        "Totals do not match the cited pages."
    )
    rejections: list[dict[str, Any]] = []

    def _reject(proposal_id: int, **kwargs: Any) -> SimpleNamespace:
        """Record the rejection call like the real repository function."""
        rejections.append({"proposal_id": proposal_id, **kwargs})
        return SimpleNamespace(id=proposal_id)

    monkeypatch.setattr(ipo_manual_page, "st", fake_st)
    monkeypatch.setattr(
        ipo_manual_page, "list_extraction_proposals", lambda **_kwargs: [proposal]
    )
    monkeypatch.setattr(ipo_manual_page, "reject_extraction_proposal", _reject)

    ipo_manual_page._render_proposal_review(ADMIN)

    assert rejections[0]["proposal_id"] == proposal.id
    assert rejections[0]["reason"] == "Totals do not match the cited pages."
    assert any("Rejected proposal" in message for message in fake_st.successes)


def test_review_section_surfaces_validation_errors_safely(monkeypatch) -> None:
    """A backend rejection (e.g. empty reason) renders as a redacted error."""
    proposal = _proposal_record()
    fake_st = _ReviewFakeStreamlit(
        button_clicks={f"ipo_proposal_reject_{proposal.id}": True}
    )

    def _reject(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        """Refuse like the real repository does for an empty reason."""
        raise IpoValidationError("A rejection requires a non-empty reason.")

    monkeypatch.setattr(ipo_manual_page, "st", fake_st)
    monkeypatch.setattr(
        ipo_manual_page, "list_extraction_proposals", lambda **_kwargs: [proposal]
    )
    monkeypatch.setattr(ipo_manual_page, "reject_extraction_proposal", _reject)

    ipo_manual_page._render_proposal_review(ADMIN)

    assert fake_st.successes == []
    assert any("non\\-empty reason" in message for message in fake_st.errors)



def test_unknown_baseline_review_never_calls_approval(monkeypatch) -> None:
    """An unknown baseline routes reviewers to manual re-entry without losing reject.

    Beginner note:
        Even a stale browser click cannot trigger approval after the button is
        disabled. The repository independently enforces the same boundary.
    """
    proposal = _proposal_record()
    fake = _ReviewFakeStreamlit(button_clicks={f"ipo_proposal_approve_{proposal.id}": True})
    monkeypatch.setattr(ipo_manual_page, "st", fake)
    monkeypatch.setattr(ipo_manual_page, "list_extraction_proposals", lambda **_kwargs: [proposal])
    def forbidden(*_args, **_kwargs):
        """Fail if an unknown-baseline browser click reaches the write boundary.

        Raises:
            AssertionError: Always, because this fixture must never be called.

        Beginner note:
            The fake button reports an old click even when disabled. The page's
            current authorization decision must suppress the backend call itself.
        """
        raise AssertionError("unknown-baseline review reached the approver")
    monkeypatch.setattr(ipo_manual_page, "approve_extraction_proposal", forbidden)
    ipo_manual_page._render_proposal_review(ADMIN)
    assert any("no trusted manual baseline" in warning for warning in fake.warnings)
    assert fake.successes == []


@pytest.mark.usefixtures("_preserve_spawn_main")
def test_real_copy_clears_every_citation_and_peer_editor_source(monkeypatch) -> None:
    """Explicit copying retains amounts and units but clears all prior PDF pages.

    Beginner note:
        A peer editor has its own persistent widget state; clearing ordinary
        text inputs alone would leave old peer citations attached to a new PDF.
        This exercises real widgets and inspects the resulting displayed table.
    """
    from ipo_manual_support import manual_payload as _payload
    from streamlit.testing.v1 import AppTest

    data = _payload(source_document_id=1)
    profile = SimpleNamespace(**vars(data), id=22, source_content_sha256=f"{1:064x}",
                              source_document_url="https://www.sebi.gov.in/filings/1.pdf")
    _install_entry_contexts(monkeypatch, {2: _draft_context(2, revision=1, profile=profile)})
    app = AppTest.from_function(_manual_entry_test_app, default_timeout=15).run()
    assert next(widget for widget in app.text_input if widget.label == "Net worth").value == ""
    next(widget for widget in app.button if widget.label == "Copy previous values").click().run()
    assert not app.exception
    assert next(widget for widget in app.text_input if widget.label == "Net worth").value == "80.0000"
    assert all(widget.value is None for widget in app.number_input)
    assert next(widget for widget in app.selectbox
                if widget.label == "Financial statement unit").value == IpoAmountUnit.CRORE_INR
    peer_table = app.dataframe[0].value
    assert peer_table.iloc[0]["company_name"] == "Peer One Ltd"
    assert pd.isna(peer_table.iloc[0]["source_page"])
    expected_revision = ipo_manual_page._neutralize_markdown("revision #22")
    expected_source = ipo_manual_page._neutralize_markdown("1.pdf")
    assert any(expected_revision in widget.value and expected_source in widget.value for widget in app.caption)


def test_review_read_failure_disables_approval_after_context_load(monkeypatch) -> None:
    """Partial authority reads must not leave a previously true approval gate open."""
    proposal = _proposal_record(baseline_manual_revision=0)
    fake = _ReviewFakeStreamlit(button_clicks={f"ipo_proposal_approve_{proposal.id}": True})
    monkeypatch.setattr(ipo_manual_page, "st", fake)
    monkeypatch.setattr(ipo_manual_page, "list_extraction_proposals", lambda **_kwargs: [proposal])
    monkeypatch.setattr(ipo_manual_page, "load_manual_edit_context", lambda *_args: _draft_context(3))
    def unavailable(*_args):
        """Model an inventory failure after the manual context loaded successfully.

        Raises:
            RuntimeError: Always, to interrupt the second authority read.

        Beginner note:
            An earlier successful check cannot leave approval enabled when a
            later required read fails. No real database outage is needed here.
        """
        raise RuntimeError("fixture inventory unavailable")
    monkeypatch.setattr(ipo_manual_page, "list_documents", unavailable)
    # The authority decisions are now the page's second read.
    monkeypatch.setattr(ipo_manual_page, "required_authority_acknowledgements", unavailable)
    approvals = []
    def approve(*_args, **_kwargs):
        """Return a revision so only an unauthorized call fails the assertion."""
        approvals.append(True)
        return SimpleNamespace(id=99)
    monkeypatch.setattr(ipo_manual_page, "approve_extraction_proposal", approve)
    ipo_manual_page._render_proposal_review(ADMIN)
    assert approvals == []
