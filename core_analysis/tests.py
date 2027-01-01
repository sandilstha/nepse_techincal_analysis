import json
import os
import re
import unittest
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
from unittest.mock import Mock, patch

import numpy as np
import pandas as pd
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from core_analysis.models import (
    AccountApproval,
    BrokerLedgerImport,
    BrokerLedgerTransaction,
    BrokerTrade,
    Holding,
    HoldingCost,
    Portfolio,
)

from core_analysis.services import IMM, msv_strategy, portfolio_analytics
from core_analysis.services.advanced_market_structure import (
    generate_dummy_ohlcv,
    run_advanced_market_structure_analysis,
)
from core_analysis.services.support_resistance import (
    build_institutional_analysis_rows,
    run_support_resistance_analysis,
)

try:
    from core_analysis.services import broker_analytics, market_insights, nepse_contributors
except ImproperlyConfigured:  # Allows `python core_analysis/tests.py` outside Django.
    broker_analytics = None
    market_insights = None
    nepse_contributors = None

try:
    from core_analysis import udf_views
except ImproperlyConfigured:  # Allows `python core_analysis/tests.py` outside Django.
    udf_views = None

try:
    from core_analysis import fundamental_views
except ImproperlyConfigured:  # Allows `python core_analysis/tests.py` outside Django.
    fundamental_views = None


@unittest.skipIf(fundamental_views is None, "Django settings unavailable")
class FundamentalGrowthValueModelTests(unittest.TestCase):
    @patch("core_analysis.fundamental_views.CompanyProfile.objects")
    @patch("core_analysis.fundamental_views.FinancialStatement.objects")
    def test_fundamental_tickers_are_grouped_by_sector_with_unclassified_last(
        self, statements, profiles
    ):
        statements.order_by.return_value.values_list.return_value.distinct.return_value = {
            "AAA", "BBB", "CCC"
        }
        profiles.filter.return_value.values_list.return_value = [
            ("CCC", "Company C", None),
            ("BBB", "Company B", "Hydropower"),
            ("AAA", "Company A", "Commercial Banks"),
        ]

        companies = fundamental_views._fundamental_tickers()

        self.assertEqual(
            [(company["symbol"], company["sector"]) for company in companies],
            [
                ("AAA", "Commercial Banks"),
                ("BBB", "Hydropower"),
                ("CCC", "Unclassified"),
            ],
        )

    def test_industry_sector_picker_renders_sectors(self):
        # The Fundamentals page is now the Industry Analysis / Smart Stock Score
        # desk: one sector <select> (banks pre-selected) instead of a per-company list.
        html = render_to_string(
            "core_analysis/fundamental_analysis.html",
            {
                "sectors": [
                    {"sector": "Commercial Banks", "companies": 20},
                    {"sector": "Hydropower", "companies": 90},
                ],
                "asset_version": "test",
            },
        )

        self.assertIn('id="ia-sector"', html)
        self.assertIn('<option value="Commercial Banks" selected>', html)
        self.assertIn('<option value="Hydropower">', html)
        self.assertNotIn('id="fa-symlist"', html)

    def test_cap_segments_use_cumulative_market_cap_share(self):
        segments = fundamental_views._gv_cap_segments(
            {"AAA": 70.0, "BBB": 20.0, "CCC": 10.0, "DDD": None}
        )

        self.assertEqual(segments["AAA"], "Large")
        self.assertEqual(segments["BBB"], "Mid")
        self.assertEqual(segments["CCC"], "Small")
        self.assertEqual(segments["DDD"], "Unclassified")

    def test_cap_segments_handle_dominant_large_cap(self):
        segments = fundamental_views._gv_cap_segments({"AAA": 95.0, "BBB": 3.0, "CCC": 2.0})

        self.assertEqual(segments["AAA"], "Large")
        self.assertEqual(segments["BBB"], "Small")
        self.assertEqual(segments["CCC"], "Small")


class AdminApprovalTests(TestCase):
    def _register(self, username, email):
        return self.client.post(
            reverse("register"),
            {
                "username": username,
                "email": email,
                "password1": "StrongPass123!",
                "password2": "StrongPass123!",
            },
        )

    def test_registration_creates_inactive_user_and_pending_admin_request(self):
        response = self._register("pendinguser", "pendinguser@example.com")
        user = get_user_model().objects.get(username="pendinguser")
        approval = user.account_approval

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("approval_pending"))
        self.assertFalse(user.is_active)
        self.assertEqual(user.email, "pendinguser@example.com")
        self.assertEqual(approval.contact_email, "pendinguser@example.com")
        self.assertEqual(approval.status, AccountApproval.PENDING)
        self.assertIsNone(approval.reviewed_at)

    def test_admin_approval_activates_user(self):
        self._register("approveuser", "approveuser@example.com")
        UserModel = get_user_model()
        reviewer = UserModel.objects.create_user(
            username="reviewer", email="reviewer@example.com", password="StrongPass123!"
        )
        user = UserModel.objects.get(username="approveuser")
        approval = user.account_approval

        approval.approve(reviewer=reviewer, note="Approved for access")

        user.refresh_from_db()
        approval.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertEqual(approval.status, AccountApproval.APPROVED)
        self.assertEqual(approval.reviewed_by, reviewer)
        self.assertEqual(approval.review_note, "Approved for access")
        self.assertIsNotNone(approval.reviewed_at)

    def test_admin_rejection_keeps_user_inactive(self):
        self._register("rejectuser", "rejectuser@example.com")
        UserModel = get_user_model()
        reviewer = UserModel.objects.create_user(
            username="reviewer", email="reviewer@example.com", password="StrongPass123!"
        )
        user = UserModel.objects.get(username="rejectuser")
        approval = user.account_approval

        approval.reject(reviewer=reviewer, note="Rejected")

        user.refresh_from_db()
        approval.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertEqual(approval.status, AccountApproval.REJECTED)
        self.assertEqual(approval.reviewed_by, reviewer)
        self.assertEqual(approval.review_note, "Rejected")
        self.assertIsNotNone(approval.reviewed_at)


class MultiPortfolioManagementTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="investor", email="investor@example.com", password="StrongPass123!"
        )
        self.client.force_login(self.user)

    @staticmethod
    def _holdings_upload(owner="SHARADA DEVI SHRESTHA"):
        content = (
            f"Holder Name :,{owner}\n"
            "Scrip,Current Balance,Last Closing Price,Last Transaction Price (LTP)\n"
            "NABIL,10,500,502\n"
        )
        return SimpleUploadedFile(
            "my-shares.csv", content.encode("utf-8"), content_type="text/csv"
        )

    @staticmethod
    def _wacc_upload():
        content = (
            "Scrip Name,WACC Calculated Quantity,WACC Rate,"
            "Total Cost of Capital,Last Modification Date\n"
            "NABIL,10,400,4000,2026-07-09\n"
        )
        return SimpleUploadedFile(
            "my-wacc.csv", content.encode("utf-8"), content_type="text/csv"
        )

    def test_holdings_report_extracts_owner_name(self):
        from core_analysis.portfolio_views import parse_holdings_report_details

        rows, skipped, owner = parse_holdings_report_details(self._holdings_upload())

        self.assertEqual(owner, "Sharada Devi Shrestha")
        self.assertEqual([row["symbol"] for row in rows], ["NABIL"])
        self.assertEqual(skipped, 1)

    def test_first_import_automatically_names_default_portfolio(self):
        self.client.get(reverse("portfolio"))
        portfolio = Portfolio.objects.get(user=self.user)

        response = self.client.post(
            reverse("portfolio_import"),
            {"portfolio_id": portfolio.id, "file": self._holdings_upload()},
        )

        portfolio.refresh_from_db()
        self.assertRedirects(
            response,
            f"{reverse('portfolio')}?portfolio={portfolio.id}",
            fetch_redirect_response=False,
        )
        self.assertEqual(portfolio.name, "Sharada Devi Shrestha")
        self.assertEqual(portfolio.holdings.count(), 1)

    def test_create_with_file_reuses_empty_default_and_imports_in_one_request(self):
        response = self.client.post(
            reverse("portfolio_manage"),
            {
                "action": "create",
                "portfolio_type": Portfolio.PERSONAL,
                "file": self._holdings_upload(),
            },
        )

        portfolio = Portfolio.objects.get(user=self.user)
        self.assertRedirects(
            response,
            f"{reverse('portfolio')}?portfolio={portfolio.id}",
            fetch_redirect_response=False,
        )
        self.assertEqual(portfolio.name, "Sharada Devi Shrestha")
        self.assertEqual(portfolio.holdings.count(), 1)

    def test_create_imports_holdings_and_wacc_together_and_honors_typed_name(self):
        response = self.client.post(
            reverse("portfolio_manage"),
            {
                "action": "create",
                "name": "Family Portfolio",
                "portfolio_type": Portfolio.PERSONAL,
                "file": self._holdings_upload(),
                "wacc_file": self._wacc_upload(),
            },
        )

        portfolio = Portfolio.objects.get(user=self.user)
        self.assertRedirects(
            response,
            f"{reverse('portfolio')}?portfolio={portfolio.id}",
            fetch_redirect_response=False,
        )
        self.assertEqual(portfolio.name, "Family Portfolio")
        self.assertEqual(portfolio.holdings.count(), 1)
        self.assertEqual(portfolio.costs.count(), 1)
        self.assertEqual(portfolio.costs.get().symbol, "NABIL")

    def test_create_controls_render_in_requested_order(self):
        response = self.client.get(reverse("portfolio"))
        html = response.content.decode()

        positions = [
            html.index('name="name"'),
            html.index('id="pf-new-portfolio-file"'),
            html.index('id="pf-new-wacc-file"'),
            html.index(">Create Portfolio</button>"),
        ]
        self.assertEqual(positions, sorted(positions))
        self.assertContains(response, 'class="pf-manager-form pf-create-series"')
        self.assertContains(response, 'class="pf-portfolio-manager" open')
        self.assertNotContains(response, 'class="pf-import-card"')
        self.assertContains(
            response,
            'class="pf-file-picker pf-file-picker-combined"',
            count=2,
        )
        self.assertContains(response, "My Shares Values")
        self.assertContains(response, "My WACC Report")
        self.assertNotContains(response, "Choose Holdings")
        self.assertNotContains(response, "Choose WACC")
        self.assertNotContains(response, "Upload WACC <small>optional</small>")

    def test_active_delete_is_kept_inside_manager_without_duplicate_toolbar(self):
        primary = Portfolio.objects.create(user=self.user, name="Saraswoti Joshi Shrestha")
        Portfolio.objects.create(user=self.user, name="Other", is_default=True)
        Holding.objects.create(
            portfolio=primary, symbol="NABIL", quantity=10, last_close=500, ltp=502
        )

        response = self.client.get(reverse("portfolio"), {"portfolio": primary.id})
        html = response.content.decode()

        manager_start = html.index("<summary>Manage portfolios</summary>")
        manager_end = html.index("</section>", manager_start)
        active_actions = html.index("<summary>Active portfolio actions</summary>")
        delete_action = html.index("Delete Portfolio", active_actions)

        self.assertNotContains(response, 'class="pf-toolbar"')
        self.assertLess(manager_start, active_actions)
        self.assertLess(active_actions, delete_action)
        self.assertLess(delete_action, manager_end)
        self.assertContains(response, "Delete Portfolio")
        self.assertNotContains(response, "Clear Holdings")
        self.assertNotContains(response, "Update Holdings")
        self.assertNotContains(response, "Import WACC (cost)")
        self.assertNotContains(response, 'id="pf-holdings-file"')
        self.assertNotContains(response, 'id="pf-wacc-file"')
        self.assertNotContains(response, "Rename active")
        self.assertNotContains(response, "Duplicate")
        self.assertNotContains(response, "Set Default")
        self.assertNotContains(response, "Archive")
        self.assertContains(response, f'data-name="{primary.name}"')
        self.assertContains(
            response,
            'class="pf-file-picker pf-file-picker-combined"',
            count=2,
        )
        element_ids = re.findall(r'\sid="([^"]+)"', html)
        self.assertEqual(len(element_ids), len(set(element_ids)))

    def test_portfolio_page_creates_default_portfolio(self):
        response = self.client.get(reverse("portfolio"))

        portfolio = Portfolio.objects.get(user=self.user)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(portfolio.name, "My Portfolio")
        self.assertEqual(portfolio.portfolio_type, Portfolio.PERSONAL)
        self.assertTrue(portfolio.is_default)
        self.assertFalse(portfolio.is_archived)

    def test_manage_create_rename_set_default_archive_and_delete(self):
        self.client.get(reverse("portfolio"))  # seeds the default legacy portfolio

        response = self.client.post(
            reverse("portfolio_manage"),
            {"action": "create", "name": "Spouse", "portfolio_type": Portfolio.SPOUSE},
        )
        spouse = Portfolio.objects.get(user=self.user, name="Spouse")
        self.assertRedirects(
            response,
            f"{reverse('portfolio')}?portfolio={spouse.id}",
            fetch_redirect_response=False,
        )
        self.assertFalse(spouse.is_default)
        self.assertEqual(spouse.portfolio_type, Portfolio.SPOUSE)

        self.client.post(
            reverse("portfolio_manage"),
            {"action": "rename", "portfolio_id": spouse.id, "name": "Family"},
        )
        spouse.refresh_from_db()
        self.assertEqual(spouse.name, "Family")

        self.client.post(
            reverse("portfolio_manage"),
            {"action": "set_default", "portfolio_id": spouse.id},
        )
        spouse.refresh_from_db()
        self.assertTrue(spouse.is_default)
        self.assertEqual(
            Portfolio.objects.filter(user=self.user, is_default=True).count(),
            1,
        )

        self.client.post(
            reverse("portfolio_manage"),
            {"action": "archive", "portfolio_id": spouse.id},
        )
        spouse.refresh_from_db()
        self.assertTrue(spouse.is_archived)
        self.assertFalse(spouse.is_default)
        self.assertTrue(Portfolio.objects.get(user=self.user, name="My Portfolio").is_default)

        self.client.post(
            reverse("portfolio_manage"),
            {"action": "delete", "portfolio_id": spouse.id},
        )
        self.assertFalse(Portfolio.objects.filter(pk=spouse.pk).exists())

    def test_duplicate_copies_holdings_and_wacc_rows_independently(self):
        source = Portfolio.objects.create(
            user=self.user, name="Personal", portfolio_type=Portfolio.PERSONAL, is_default=True
        )
        Holding.objects.create(portfolio=source, symbol="NABIL", quantity=10, last_close=500, ltp=502)
        HoldingCost.objects.create(
            portfolio=source, symbol="NABIL", wacc_rate=400, quantity=10, total_cost=4000
        )

        self.client.post(
            reverse("portfolio_manage"),
            {"action": "duplicate", "portfolio_id": source.id},
        )

        duplicate = Portfolio.objects.get(user=self.user, name="Personal Copy")
        self.assertFalse(duplicate.is_default)
        self.assertEqual(duplicate.holdings.count(), 1)
        self.assertEqual(duplicate.costs.count(), 1)
        self.assertNotEqual(duplicate.holdings.first().portfolio_id, source.id)

    def test_delete_active_duplicate_cascades_data_and_keeps_an_active_portfolio(self):
        primary = Portfolio.objects.create(user=self.user, name="Primary", is_default=True)
        duplicate = Portfolio.objects.create(user=self.user, name="Primary Copy")
        Holding.objects.create(
            portfolio=duplicate, symbol="NABIL", quantity=10, last_close=500, ltp=502
        )
        HoldingCost.objects.create(
            portfolio=duplicate, symbol="NABIL", wacc_rate=400, quantity=10, total_cost=4000
        )

        response = self.client.post(
            reverse("portfolio_manage"),
            {"action": "delete", "portfolio_id": duplicate.id},
        )

        self.assertRedirects(
            response,
            f"{reverse('portfolio')}?portfolio={primary.id}",
            fetch_redirect_response=False,
        )
        self.assertFalse(Portfolio.objects.filter(pk=duplicate.pk).exists())
        self.assertTrue(Portfolio.objects.filter(pk=primary.pk, is_default=True).exists())

    def test_last_active_portfolio_cannot_be_deleted(self):
        portfolio = Portfolio.objects.create(user=self.user, name="Only", is_default=True)

        response = self.client.post(
            reverse("portfolio_manage"),
            {"action": "delete", "portfolio_id": portfolio.id},
        )

        self.assertRedirects(
            response,
            f"{reverse('portfolio')}?portfolio={portfolio.id}",
            fetch_redirect_response=False,
        )
        self.assertTrue(Portfolio.objects.filter(pk=portfolio.pk).exists())

    def test_portfolio_names_are_case_insensitively_unique(self):
        Portfolio.objects.create(user=self.user, name="Personal", is_default=True)

        self.client.post(
            reverse("portfolio_manage"),
            {"action": "create", "name": "personal", "portfolio_type": Portfolio.PERSONAL},
        )

        self.assertEqual(Portfolio.objects.filter(user=self.user).count(), 1)

    def test_compact_selector_replaces_redundant_portfolio_tabs(self):
        Portfolio.objects.create(user=self.user, name="Primary", is_default=True)
        Portfolio.objects.create(user=self.user, name="Primary Copy")

        response = self.client.get(reverse("portfolio"))

        self.assertContains(response, 'id="pf-portfolio-select"')
        self.assertContains(response, "Primary (default)")
        self.assertContains(response, "Primary Copy")
        self.assertNotContains(response, 'class="pf-portfolio-tabs"')
        self.assertNotContains(response, 'class="pf-tab-delete"')

    def test_portfolio_data_api_uses_requested_portfolio(self):
        p1 = Portfolio.objects.create(user=self.user, name="Personal", is_default=True)
        p2 = Portfolio.objects.create(user=self.user, name="Client", portfolio_type=Portfolio.CLIENT)

        with patch(
            "core_analysis.services.portfolio_analytics.build_portfolio_payload",
            side_effect=lambda portfolio, **kwargs: {"ok": True, "portfolio": portfolio.name},
        ):
            response = self.client.get(reverse("portfolio_data_api"), {"portfolio": p2.id})

        payload = json.loads(response.content)
        self.assertEqual(payload["portfolio_id"], p2.id)
        self.assertEqual(payload["portfolio_name"], "Client")
        self.assertEqual(payload["portfolio_type"], Portfolio.CLIENT)
        p1.refresh_from_db()
        self.assertTrue(p1.is_default)

    def test_portfolio_data_api_passes_liquidity_stress_assumptions(self):
        portfolio = Portfolio.objects.create(user=self.user, name="Personal", is_default=True)

        with patch(
            "core_analysis.services.portfolio_analytics.build_portfolio_payload",
            return_value={"ok": True, "portfolio": portfolio.name},
        ) as build:
            response = self.client.get(
                reverse("portfolio_data_api"),
                {"participation": "25", "liquidation_pct": "62.5"},
            )

        self.assertEqual(response.status_code, 200)
        build.assert_called_once_with(
            portfolio,
            participation_rate="25",
            liquidation_target="62.5",
        )

    def test_portfolio_data_api_rejects_another_users_portfolio(self):
        other = get_user_model().objects.create_user(username="other-investor")
        foreign = Portfolio.objects.create(user=other, name="Private")

        response = self.client.get(
            reverse("portfolio_data_api"), {"portfolio": foreign.id}
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"ok": False, "error": "Portfolio not found."})

    def test_import_and_clear_never_fall_back_from_a_foreign_portfolio_id(self):
        own = Portfolio.objects.create(user=self.user, name="Own", is_default=True)
        Holding.objects.create(
            portfolio=own, symbol="NABIL", quantity=25, last_close=500, ltp=502
        )
        HoldingCost.objects.create(
            portfolio=own, symbol="NABIL", wacc_rate=400, quantity=25, total_cost=10_000
        )
        other = get_user_model().objects.create_user(username="foreign-owner")
        foreign = Portfolio.objects.create(user=other, name="Foreign", is_default=True)

        self.client.post(
            reverse("portfolio_import"),
            {"portfolio_id": foreign.id, "file": self._holdings_upload()},
        )
        self.client.post(
            reverse("portfolio_wacc_import"),
            {"portfolio_id": foreign.id, "file": self._wacc_upload()},
        )
        self.client.post(reverse("portfolio_clear"), {"portfolio_id": foreign.id})

        self.assertEqual(own.holdings.get().quantity, 25)
        self.assertEqual(own.costs.get().wacc_rate, 400)
        self.assertFalse(foreign.holdings.exists())
        self.assertFalse(foreign.costs.exists())

    def test_import_rejects_unsupported_extension_without_replacing_holdings(self):
        portfolio = Portfolio.objects.create(user=self.user, name="Own", is_default=True)
        Holding.objects.create(portfolio=portfolio, symbol="NABIL", quantity=25)
        disguised_csv = SimpleUploadedFile(
            "my-shares.exe",
            b"Scrip,Current Balance\nCHCL,99\n",
            content_type="application/octet-stream",
        )

        response = self.client.post(
            reverse("portfolio_import"),
            {"portfolio_id": portfolio.id, "file": disguised_csv},
            follow=True,
        )

        self.assertContains(response, "Unsupported holdings file")
        self.assertEqual(list(portfolio.holdings.values_list("symbol", flat=True)), ["NABIL"])

    def test_archiving_with_limited_update_fields_also_clears_default(self):
        portfolio = Portfolio.objects.create(user=self.user, name="Own", is_default=True)

        portfolio.is_archived = True
        portfolio.save(update_fields=["is_archived"])
        portfolio.refresh_from_db()

        self.assertTrue(portfolio.is_archived)
        self.assertFalse(portfolio.is_default)


class PortfolioBrokerLedgerTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="ledger-investor", password="StrongPass123!"
        )
        self.client.force_login(self.user)
        self.portfolio = Portfolio.objects.create(
            user=self.user, name="Ledger Portfolio", is_default=True
        )
        Holding.objects.create(
            portfolio=self.portfolio, symbol="NABIL", quantity=5, last_close=130, ltp=130
        )
        HoldingCost.objects.create(
            portfolio=self.portfolio,
            symbol="NABIL",
            wacc_rate=101,
            quantity=5,
            total_cost=505,
            modified="2026-07-13 10:00:00",
        )

    @staticmethod
    def _ledger_upload(name="account-statement.csv", extra_line=""):
        content = (
            "Account Name: 7: Test Investor\n"
            "From Date: 07/13/2026\n"
            "To Date: 07/13/2026\n"
            "Fiscal Year: 2082/83\n"
            "SN,Date AD,Date BS,Voucher No.,Particulars,Reference No.,Branch,Debit,Credit,Balance\n"
            "1,,,,Opening Balance,,,,,0.00\n"
            "2,07/13/2026,2083-03-29,JV/000001/R/082-083,Received from Test Investor,R/000001/082-083,KTM,,1000.00,1000.00 CR\n"
            "3,07/13/2026,2083-03-29,JV/000002/B/082-083,Receivable from client for purchase bill no. B/000002/082-083 (NABIL 10 kitta @ 100.00),B/000002/082-083,KTM,1010.00,,10.00 DR\n"
            "4,07/13/2026,2083-03-29,JV/000003/S/082-083,Payable to client for sell bill no. S/000003/082-083 (NABIL 5 kitta @ 120.00),S/000003/082-083,KTM,,590.00,580.00 CR\n"
            f"{extra_line}"
        )
        return SimpleUploadedFile(name, content.encode("utf-8"), content_type="text/csv")

    def _import(self, upload=None, portfolio=None):
        return self.client.post(
            reverse("portfolio_ledger_import"),
            {
                "portfolio_id": (portfolio or self.portfolio).id,
                "file": upload or self._ledger_upload(),
            },
        )

    def test_fiscal_year_uses_exact_bs_month_boundary(self):
        from core_analysis.services.portfolio_ledger import fiscal_year_from_dates

        self.assertEqual(fiscal_year_from_dates("2082-03-30"), "2081/82")
        self.assertEqual(fiscal_year_from_dates("2082-04-01"), "2082/83")

    def test_import_persists_cash_transactions_trade_legs_and_metadata(self):
        response = self._import()

        self.assertRedirects(
            response,
            f"{reverse('portfolio')}?portfolio={self.portfolio.id}",
            fetch_redirect_response=False,
        )
        batch = BrokerLedgerImport.objects.get(portfolio=self.portfolio)
        self.assertEqual(batch.account_code, "7")
        self.assertEqual(batch.account_name, "Test Investor")
        self.assertEqual(batch.source_fiscal_year, "2082/83")
        self.assertEqual(batch.imported_rows, 4)
        self.assertEqual(batch.warning_count, 0)
        self.assertEqual(BrokerLedgerTransaction.objects.filter(portfolio=self.portfolio).count(), 4)
        self.assertEqual(BrokerTrade.objects.filter(transaction__portfolio=self.portfolio).count(), 2)
        sale = BrokerLedgerTransaction.objects.get(
            portfolio=self.portfolio, transaction_type=BrokerLedgerTransaction.SELL
        )
        self.assertEqual(sale.derived_deductions, Decimal("10.00"))
        self.assertEqual(sale.balance, Decimal("580.00"))
        self.assertEqual(sale.fiscal_year, "2082/83")

    def test_weighted_average_realized_pl_cash_and_reconciliation(self):
        from core_analysis.services.portfolio_ledger import build_ledger_dashboard

        self._import()
        dashboard = build_ledger_dashboard(self.portfolio, fiscal_year="2082/83")

        self.assertEqual(dashboard["summary"]["purchases"], Decimal("1010.00"))
        self.assertEqual(dashboard["summary"]["sales"], Decimal("590.00"))
        self.assertEqual(dashboard["summary"]["charges_and_taxes"], Decimal("20.00"))
        self.assertEqual(dashboard["summary"]["realized_pl"], Decimal("85.00"))
        self.assertEqual(dashboard["summary"]["realized_pl_confirmed"], Decimal("85.00"))
        self.assertEqual(dashboard["summary"]["realized_coverage_pct"], Decimal("100.00"))
        self.assertEqual(dashboard["summary"]["closing_balance"], Decimal("580.00"))
        self.assertEqual(dashboard["mismatched_symbols"], 0)

    def test_missing_opening_lot_uses_labelled_wacc_estimate(self):
        from core_analysis.services.portfolio_ledger import build_ledger_dashboard

        content = (
            "SN,Date AD,Date BS,Voucher No.,Particulars,Reference No.,Branch,Debit,Credit,Balance\n"
            "1,,,,Opening Balance,,,,,0.00\n"
            "2,07/13/2026,2083-03-29,JV/000010/S/082-083,Payable to client for sell bill no. S/000010/082-083 (NABIL 5 kitta @ 120.00),S/000010/082-083,KTM,,590.00,590.00 CR\n"
        )
        self._import(
            SimpleUploadedFile("opening-gap.csv", content.encode(), content_type="text/csv")
        )

        summary = build_ledger_dashboard(self.portfolio, "2082/83")["summary"]
        self.assertEqual(summary["realized_pl_confirmed"], Decimal("0.00"))
        self.assertEqual(summary["realized_pl_estimated"], Decimal("85.00"))
        self.assertEqual(summary["estimated_sale_qty"], Decimal("5.00"))
        self.assertEqual(summary["realized_coverage_pct"], Decimal("0.00"))

    def test_sequence_and_running_balance_gaps_are_flagged(self):
        from core_analysis.services.portfolio_ledger import build_ledger_dashboard

        content = (
            "SN,Date AD,Date BS,Voucher No.,Particulars,Reference No.,Branch,Debit,Credit,Balance\n"
            "1,,,,Opening Balance,,,,,0.00\n"
            "3,07/13/2026,2083-03-29,JV/000020/R/082-083,Received from Test,R/000020/082-083,KTM,,100.00,90.00 CR\n"
        )
        self._import(
            SimpleUploadedFile("gapped.csv", content.encode(), content_type="text/csv")
        )

        gap = BrokerLedgerTransaction.objects.get(source_row_no=3)
        self.assertTrue(gap.sequence_gap)
        self.assertTrue(gap.balance_mismatch)
        self.assertEqual(build_ledger_dashboard(self.portfolio)["integrity_issue_count"], 1)

    def test_exact_reimport_is_idempotent(self):
        self._import()
        self._import()

        self.assertEqual(BrokerLedgerImport.objects.filter(portfolio=self.portfolio).count(), 1)
        self.assertEqual(BrokerLedgerTransaction.objects.filter(portfolio=self.portfolio).count(), 4)
        self.assertEqual(BrokerTrade.objects.filter(transaction__portfolio=self.portfolio).count(), 2)

    def test_overlapping_different_file_skips_duplicate_transaction_fingerprints(self):
        self._import()
        self._import(self._ledger_upload(name="overlap.csv", extra_line="\n"))

        self.assertEqual(BrokerLedgerImport.objects.filter(portfolio=self.portfolio).count(), 2)
        latest = BrokerLedgerImport.objects.filter(portfolio=self.portfolio).order_by("-id").first()
        self.assertEqual(latest.imported_rows, 0)
        self.assertEqual(latest.duplicate_rows, 4)
        self.assertEqual(BrokerLedgerTransaction.objects.filter(portfolio=self.portfolio).count(), 4)

    def test_identical_rows_in_one_file_are_all_imported(self):
        """Two genuinely distinct rows that look identical (same day, blank
        voucher/reference, same amount — e.g. repeated DP charges) must both
        import. They share every fingerprinted field except the running
        balance, so the parser has to disambiguate them per occurrence rather
        than collapse them into one / crash on the unique constraint."""
        content = (
            "SN,Date AD,Date BS,Voucher No.,Particulars,Reference No.,Branch,Debit,Credit,Balance\n"
            "1,,,,Opening Balance,,,,,1000.00\n"
            "2,07/13/2026,2083-03-29,,DP Charge,,KTM,25.00,,975.00 DR\n"
            "3,07/13/2026,2083-03-29,,DP Charge,,KTM,25.00,,950.00 DR\n"
        )
        response = self._import(
            SimpleUploadedFile("dp-charges.csv", content.encode(), content_type="text/csv")
        )

        self.assertRedirects(
            response,
            f"{reverse('portfolio')}?portfolio={self.portfolio.id}",
            fetch_redirect_response=False,
        )
        batch = BrokerLedgerImport.objects.get(portfolio=self.portfolio)
        self.assertEqual(batch.imported_rows, 3)
        self.assertEqual(batch.duplicate_rows, 0)
        self.assertEqual(
            BrokerLedgerTransaction.objects.filter(portfolio=self.portfolio).count(), 3
        )
        # Re-importing the same file stays idempotent (file-hash short-circuit).
        self._import(
            SimpleUploadedFile("dp-charges.csv", content.encode(), content_type="text/csv")
        )
        self.assertEqual(
            BrokerLedgerTransaction.objects.filter(portfolio=self.portfolio).count(), 3
        )

    def test_foreign_portfolio_cannot_be_mutated(self):
        other = get_user_model().objects.create_user(username="ledger-other")
        foreign = Portfolio.objects.create(user=other, name="Private")

        self._import(portfolio=foreign)

        self.assertFalse(foreign.ledger_transactions.exists())
        self.assertFalse(self.portfolio.ledger_transactions.exists())

    def test_page_filters_fy_and_exposes_accounting_summary(self):
        self._import()
        Holding.objects.filter(portfolio=self.portfolio, symbol="NABIL").update(quantity=6)

        response = self.client.get(
            reverse("portfolio"), {"portfolio": self.portfolio.id, "fy": "2082/83"}
        )

        self.assertContains(response, "Broker Ledger &amp; Fiscal Year")
        self.assertContains(response, "FY 2082/83 Transactions")
        self.assertContains(response, "Realized P/L")
        self.assertContains(response, "85.00")
        self.assertContains(response, "JV/000003/S/082-083")
        self.assertContains(response, 'class="pf-create-panel pf-ledger-manager-panel"')
        self.assertContains(response, 'id="pf-ledger-file"', count=1)
        self.assertContains(response, 'class="pf-reconciliation pf-ledger-collapse" open', count=1)
        self.assertContains(response, "Holdings/WACC reconciliation", count=1)
        self.assertContains(response, 'class="pf-ledger-transactions pf-ledger-collapse" open')
        self.assertContains(response, 'class="pf-ledger-toggle-hide">Hide</b>')
        self.assertContains(response, 'class="pf-ledger-toggle-show">Show</b>')
        self.assertContains(response, "Risk Decomposition &amp; Sector Exposure", count=1)
        self.assertContains(response, 'id="pf-factors"', count=1)
        self.assertContains(response, 'id="pf-sector-donut"', count=1)

        html = response.content.decode()
        manager_start = html.index("<summary>Manage portfolios</summary>")
        manager_end = html.index("</section>", manager_start)
        ledger_controls = html.index("Broker Account Statement")
        self.assertLess(manager_start, ledger_controls)
        self.assertLess(ledger_controls, manager_end)
        risk_sector_card = html.index('id="pf-risk-sector-decomposition"')
        factor_view = html.index('id="pf-factors"')
        sector_view = html.index('id="pf-sector-donut"')
        combined_card = html.index('id="pf-concentration-reconciliation"')
        concentration = html.index("Concentration &amp; Attribution", combined_card)
        reconciliation = html.index("Holdings/WACC reconciliation")
        ledger_section = html.index('id="broker-ledger"')
        transactions = html.index("FY 2082/83 Transactions")
        self.assertLess(risk_sector_card, factor_view)
        self.assertLess(factor_view, sector_view)
        self.assertLess(sector_view, combined_card)
        self.assertLess(combined_card, concentration)
        self.assertLess(concentration, reconciliation)
        self.assertLess(reconciliation, ledger_section)
        self.assertLess(ledger_section, transactions)

    def test_empty_portfolio_keeps_reconciliation_in_ledger_fallback(self):
        self._import()
        self.portfolio.holdings.all().delete()

        response = self.client.get(reverse("portfolio"), {"portfolio": self.portfolio.id})

        html = response.content.decode()
        self.assertNotContains(response, 'id="pf-concentration-reconciliation"')
        self.assertContains(response, "Holdings/WACC reconciliation", count=1)
        self.assertLess(html.index('id="broker-ledger"'), html.index("Holdings/WACC reconciliation"))

    def test_fy_transactions_paginate_five_rows_at_a_time(self):
        extra = (
            "5,07/13/2026,2083-03-29,JV/000004/R/082-083,Received from Test,R/000004/082-083,KTM,,10.00,590.00 CR\n"
            "6,07/13/2026,2083-03-29,JV/000005/R/082-083,Received from Test,R/000005/082-083,KTM,,10.00,600.00 CR\n"
            "7,07/13/2026,2083-03-29,JV/000006/R/082-083,Received from Test,R/000006/082-083,KTM,,10.00,610.00 CR\n"
            "8,07/13/2026,2083-03-29,JV/000007/R/082-083,Received from Test,R/000007/082-083,KTM,,10.00,620.00 CR\n"
        )
        self._import(self._ledger_upload(name="paged-ledger.csv", extra_line=extra))

        first = self.client.get(
            reverse("portfolio"),
            {"portfolio": self.portfolio.id, "fy": "2082/83", "ledger_page": 1},
        )
        self.assertEqual(len(first.context["ledger"]["transactions"]), 5)
        self.assertContains(first, "Page 1 of 2")
        self.assertContains(first, "JV/000007/R/082-083")
        self.assertNotContains(first, "JV/000001/R/082-083")

        second = self.client.get(
            reverse("portfolio"),
            {"portfolio": self.portfolio.id, "fy": "2082/83", "ledger_page": 2},
        )
        self.assertEqual(len(second.context["ledger"]["transactions"]), 2)
        self.assertContains(second, "Page 2 of 2")
        self.assertContains(second, "JV/000001/R/082-083")

    def test_duplicate_portfolio_copies_ledger_independently(self):
        self._import()

        self.client.post(
            reverse("portfolio_manage"),
            {"action": "duplicate", "portfolio_id": self.portfolio.id},
        )

        duplicate = Portfolio.objects.get(user=self.user, name="Ledger Portfolio Copy")
        self.assertEqual(duplicate.ledger_imports.count(), 1)
        self.assertEqual(duplicate.ledger_transactions.count(), 4)
        self.assertEqual(BrokerTrade.objects.filter(transaction__portfolio=duplicate).count(), 2)
        self.assertNotEqual(
            duplicate.ledger_transactions.first().portfolio_id,
            self.portfolio.id,
        )


class PortfolioStressAnalyticsTests(SimpleTestCase):
    def test_latest_prices_include_previous_close_for_daily_gain_loss(self):
        latest = date(2026, 7, 10)
        with (
            patch.object(portfolio_analytics, "_latest_session", return_value=latest),
            patch("core_analysis.models.NepseDailyStockPrice.objects") as objects,
        ):
            objects.filter.return_value.order_by.return_value.values_list.return_value = [
                ("NABIL", latest, Decimal("510.00"), Decimal("1000000"), Decimal("500.00")),
            ]

            prices = portfolio_analytics._latest_prices(["NABIL"])

        self.assertEqual(prices["NABIL"], (510.0, latest, 1000000.0, 500.0))

    def test_float_coercion_rejects_non_finite_values(self):
        self.assertEqual(portfolio_analytics._f(float("nan"), 7.0), 7.0)
        self.assertEqual(portfolio_analytics._f(float("inf"), 7.0), 7.0)

    def test_liquidation_milestones_use_parallel_position_capacity(self):
        rows = [
            {"value": 1000.0, "adv_qty": 100.0, "price": 10.0},
            {"value": 1000.0, "adv_qty": 50.0, "price": 10.0},
        ]

        self.assertAlmostEqual(
            portfolio_analytics._days_to_liquidate_value(rows, 2000.0, 25, 0.10),
            10 / 3,
            places=4,
        )
        self.assertAlmostEqual(
            portfolio_analytics._days_to_liquidate_value(rows, 2000.0, 50, 0.10),
            20 / 3,
            places=4,
        )
        self.assertAlmostEqual(
            portfolio_analytics._days_to_liquidate_value(rows, 2000.0, 75, 0.10),
            10.0,
            places=4,
        )
        self.assertAlmostEqual(
            portfolio_analytics._days_to_liquidate_value(rows, 2000.0, 100, 0.10),
            20.0,
            places=4,
        )

    def test_liquidation_target_reports_unreachable_untradeable_value(self):
        rows = [
            {"value": 500.0, "adv_qty": 100.0, "price": 10.0},
            {"value": 500.0, "adv_qty": 0.0, "price": 10.0},
        ]

        self.assertIsNone(
            portfolio_analytics._days_to_liquidate_value(rows, 1000.0, 75, 0.20)
        )

    def test_liquidity_risk_labels_match_required_bands(self):
        self.assertEqual(portfolio_analytics._liquidity_risk_label("liquid"), "Low")
        self.assertEqual(portfolio_analytics._liquidity_risk_label("moderate"), "Moderate")
        self.assertEqual(portfolio_analytics._liquidity_risk_label("illiquid"), "High")
        self.assertEqual(
            portfolio_analytics._liquidity_risk_label("untradeable"),
            "Very High",
        )

    def test_var_matrix_contains_all_horizons_confidences_and_methods(self):
        start = date(2026, 1, 1)
        returns = [
            -0.08, -0.05, -0.03, -0.02, -0.01,
            0.0, 0.01, 0.02, 0.03, 0.04,
        ] * 4
        stock_returns = {
            "AAA": {
                start + timedelta(days=offset): value
                for offset, value in enumerate(returns)
            }
        }

        risk = portfolio_analytics._risk_block(
            {"AAA": 1.0},
            100000.0,
            1.2,
            stock_returns,
            {"value": 2800.0, "highest": 3200.0},
        )
        var = risk["var"]

        for method in ("hist", "param"):
            for confidence in ("95", "99"):
                for horizon in ("1d", "10d"):
                    self.assertIn(f"{method}_{confidence}_{horizon}_pct", var)
                    self.assertIn(f"{method}_{confidence}_{horizon}_rs", var)
        for confidence in ("95", "99"):
            for horizon in ("1d", "10d"):
                self.assertIn(f"cvar_{confidence}_{horizon}_pct", var)
        self.assertGreaterEqual(var["cvar_95_1d_pct"], var["hist_95_1d_pct"])
        self.assertGreater(var["param_99_10d_pct"], var["param_95_10d_pct"])

    def test_beta_stress_scenarios_include_required_targets_and_nav(self):
        scenarios = portfolio_analytics._beta_stress_scenarios(
            1.1,
            100000.0,
            {"value": 2800.0, "highest": 3250.0},
        )
        labels = {row["label"] for row in scenarios}

        self.assertTrue({
            "Current NEPSE",
            "NEPSE -20%", "NEPSE -10%", "NEPSE -5%",
            "NEPSE +5%", "NEPSE +10%", "NEPSE +20%",
            "NEPSE at 3,200", "NEPSE at all-time high",
        }.issubset(labels))
        current = next(row for row in scenarios if row["kind"] == "current")
        self.assertEqual(current["shock"], 0.0)
        self.assertEqual(current["impact_rs"], 0.0)
        self.assertEqual(current["portfolio_value"], 100000.0)
        self.assertEqual(current["target_index"], 2800.0)
        for row in scenarios:
            self.assertAlmostEqual(
                row["portfolio_value"],
                100000.0 + row["impact_rs"],
                places=2,
            )
            self.assertEqual(row["nav"], row["portfolio_value"])

    def test_beta_stress_merges_3200_with_nearby_all_time_high(self):
        scenarios = portfolio_analytics._beta_stress_scenarios(
            0.8,
            100000.0,
            {
                "value": 2622.0,
                "highest": 3198.0,
                "highest_date": "2021-08-18",
            },
        )
        target_rows = [row for row in scenarios if row["kind"] not in ("shock", "current")]

        self.assertEqual(len(target_rows), 1)
        self.assertEqual(target_rows[0]["label"], "NEPSE 3,200 / ATH")
        self.assertEqual(target_rows[0]["target_index"], 3200.0)
        self.assertIn("3,198.00", target_rows[0]["reference"])
        self.assertIn("2021-08-18", target_rows[0]["reference"])


@unittest.skipIf(udf_views is None, "Django settings unavailable")
class UdfChartBarsTests(SimpleTestCase):
    def test_index_search_returns_all_configured_subindices(self):
        request = RequestFactory().get(
            "/insights/udf/search",
            {"type": "index", "limit": "50"},
        )

        response = udf_views.udf_search(request)
        payload = json.loads(response.content)

        self.assertEqual(
            {row["symbol"] for row in payload},
            set(udf_views.INDEX_TICKERS),
        )

    def test_chart_bars_appends_live_index_bar(self):
        stored = [(date(2026, 6, 15), 1.0, 2.0, 0.5, 1.5, 1000)]
        live = (date(2026, 6, 16), 2.0, 3.0, 1.5, 2.5, 2000)

        with (
            patch.object(udf_views, "_bars", return_value=stored) as bars,
            patch.object(udf_views, "_live_index_bar", return_value=live),
        ):
            result = udf_views._chart_bars("index", "NEPSE INDEX", None, date(2026, 6, 16), 5000)

        bars.assert_called_once_with("index", "NEPSE INDEX", None, date(2026, 6, 16), 5000)
        self.assertEqual(result, stored + [live])

    def test_chart_bars_keeps_synced_bar_over_live_same_day(self):
        # Once the post-close sync has written today's row, that EOD bar is
        # authoritative — the live snapshot (which can lag a session behind the
        # official close) must NOT overwrite it, or the candle's close can fall
        # below its own low. See _append_live_index_bar.
        stored = [(date(2026, 6, 16), 2632.96, 2638.17, 2603.44, 2608.33, 6592209)]
        live = (date(2026, 6, 16), 2631.55, 2638.17, 2584.79, 2584.79, 6592209)

        with (
            patch.object(udf_views, "_bars", return_value=stored),
            patch.object(udf_views, "_live_index_bar", return_value=live),
        ):
            result = udf_views._chart_bars("index", "NEPSE INDEX", None, date(2026, 6, 16), 5000)

        self.assertEqual(result, stored)

    def _nepse_live(self, sub_row, headline):
        return (
            patch.object(udf_views, "fetch_subindices", return_value={"NepseIndex": sub_row}),
            patch.object(udf_views, "fetch_contributors", return_value={"index": headline}),
        )

    def test_live_bar_rejects_headline_rolled_past_the_close(self):
        # 2026-09-14, after the close but before the EOD sync. The contributors
        # feed had rolled a session: prev_close 2585.04 was the day's true close,
        # and value 2610.83 re-applied the day's +1% on top of it. The candle must
        # close at the sub-index close, not at a high the market never printed.
        stored = [(date(2026, 9, 11), 2531.55, 2559.49, 2524.55, 2559.49, 10765179)]
        sub = {"businessDate": "2026-09-14", "openIndex": 2559.49, "highIndex": 2587.47,
               "lowIndex": 2556.90, "closingIndex": 2585.04, "turnoverVolume": 10666631}
        subs, contrib = self._nepse_live(sub, {"value": 2610.83, "prev_close": 2585.04})

        with patch.object(udf_views, "_bars", return_value=stored), subs, contrib:
            result = udf_views._chart_bars("index", "NEPSE INDEX", None, date(2026, 9, 14), 5000)

        bar = result[-1]
        self.assertEqual(bar[0], date(2026, 9, 14))
        self.assertAlmostEqual(bar[4], 2585.04)
        self.assertAlmostEqual(bar[2], 2587.47)      # high not stretched to the bogus value
        self.assertLessEqual(bar[4], bar[2])

    def test_live_bar_uses_headline_intraday_when_session_matches(self):
        # Intraday the sub-index close is not published yet; the headline value is
        # the live index and references the stored previous close, so it is used.
        stored = [(date(2026, 9, 11), 2531.55, 2559.49, 2524.55, 2559.49, 10765179)]
        sub = {"businessDate": "2026-09-14", "openIndex": 2559.49, "highIndex": 2570.10,
               "lowIndex": 2556.90, "closingIndex": 0, "turnoverVolume": 5000000}
        subs, contrib = self._nepse_live(sub, {"value": 2566.20, "prev_close": 2559.49})

        with patch.object(udf_views, "_bars", return_value=stored), subs, contrib:
            result = udf_views._chart_bars("index", "NEPSE INDEX", None, date(2026, 9, 14), 5000)

        self.assertAlmostEqual(result[-1][4], 2566.20)


class WaccImportTests(SimpleTestCase):
    def test_holdings_normalizer_rejects_non_positive_and_non_finite_balances(self):
        from core_analysis.portfolio_views import _normalize_holdings_table

        table = [
            ["Scrip", "Current Balance", "Last Closing Price", "LTP"],
            ["NEG", "-1", "100", "100"],
            ["NAN", "NaN", "100", "100"],
            ["INF", "Infinity", "100", "100"],
            ["OK", "2", "-100", "101"],
        ]

        rows, skipped = _normalize_holdings_table(table)

        self.assertEqual([row["symbol"] for row in rows], ["OK"])
        self.assertIsNone(rows[0]["last_close"])
        self.assertEqual(rows[0]["ltp"], 101)
        self.assertEqual(skipped, 3)

    def test_normalizers_reject_unreasonable_position_counts(self):
        from core_analysis.portfolio_views import MAX_IMPORT_ROWS, _normalize_holdings_table

        table = [["Scrip", "Current Balance"]]
        table.extend([f"S{i}", "1"] for i in range(MAX_IMPORT_ROWS + 1))

        with self.assertRaisesRegex(ValueError, "too many holdings"):
            _normalize_holdings_table(table)

    def test_wacc_normalizer_rejects_invalid_or_out_of_range_values(self):
        from core_analysis.portfolio_views import _normalize_wacc_table

        table = [
            ["Scrip Name", "WACC Calculated Quantity", "WACC Rate", "Total Cost"],
            ["NEG", "10", "-1", "100"],
            ["INF", "10", "Infinity", "100"],
            ["HUGE", "10", "1e50", "100"],
            ["SYMBOL-THAT-IS-FAR-TOO-LONG", "10", "100", "1000"],
            ["OK", "10", "100", "1000"],
        ]

        rows, skipped = _normalize_wacc_table(table)

        self.assertEqual([row["symbol"] for row in rows], ["OK"])
        self.assertEqual(skipped, 4)

    def test_normalize_maps_newline_headers_and_skips_noise(self):
        from core_analysis.portfolio_views import _normalize_wacc_table
        # Mirrors pdfplumber's extraction: header cells carry embedded newlines.
        table = [
            ["S.N.", "Scrip Name", "WACC\nCalculated\nQuantity", "WACC Rate",
             "Total Cost of\nCapital", "Last\nModification\nDate"],
            ["1.", "GCIL", "2", "252.2728", "504.5455", "2026-03-12 14:28:46"],
            ["2.", "HBL", "10", "157.0", "1570.0", "2025-09-26 13:19:15"],
            ["", "", "", "", "", ""],                       # blank row
            ["", "Total :", "", "", "", ""],                # summary row
        ]
        rows, skipped = _normalize_wacc_table(table)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], {
            "symbol": "GCIL", "wacc_rate": 252.2728, "quantity": 2.0,
            "total_cost": 504.5455, "modified": "2026-03-12 14:28:46",
        })
        self.assertEqual(rows[1]["symbol"], "HBL")
        self.assertEqual(rows[1]["wacc_rate"], 157.0)
        self.assertGreaterEqual(skipped, 1)  # the "Total :" line is skipped


class RrgAnalyticsTests(unittest.TestCase):
    @staticmethod
    def _price_frame(start, closes):
        return pd.DataFrame({
            "business_date": pd.date_range(start, periods=len(closes), freq="D"),
            "close_price_adj": closes,
        })

    def test_rrg_formula_reports_overlap_quality(self):
        from core_analysis.services.RGG_Chart import run_rrg_simulation

        stock = self._price_frame("2026-01-01", [100 + i * 1.8 for i in range(30)])
        benchmark = self._price_frame("2026-01-01", [1000 + i * 4.0 for i in range(30)])

        metrics, rows = run_rrg_simulation(stock, benchmark, lookback=5)

        self.assertNotIn("error", metrics)
        self.assertEqual(metrics["source_bars"], 30)
        self.assertEqual(metrics["benchmark_bars"], 30)
        self.assertEqual(metrics["matched_bars"], 30)
        self.assertEqual(metrics["data_points"], len(rows))
        self.assertEqual(len(rows), 22)
        self.assertAlmostEqual(rows.iloc[-1]["RS"], (stock.iloc[-1]["close_price_adj"] / benchmark.iloc[-1]["close_price_adj"]) * 100.0)
        self.assertTrue(np.isfinite(rows.iloc[-1]["RS_Ratio"]))
        self.assertTrue(np.isfinite(rows.iloc[-1]["RS_Momentum"]))

    def test_rrg_formula_rejects_sparse_overlap(self):
        from core_analysis.services.RGG_Chart import run_rrg_simulation

        stock = self._price_frame("2026-01-01", [100 + i for i in range(30)])
        benchmark = self._price_frame("2026-01-01", [1000 + i for i in range(8)])

        metrics, rows = run_rrg_simulation(stock, benchmark, lookback=5)

        self.assertIn("Insufficient overlapping data", metrics["error"])
        self.assertEqual(metrics["source_bars"], 30)
        self.assertEqual(metrics["benchmark_bars"], 8)
        self.assertEqual(metrics["matched_bars"], 8)
        self.assertTrue(rows.empty)

    def test_indices_rrg_preserves_skip_reason_and_shared_bar_count(self):
        from core_analysis.services.RGG_indices import run_rrg_indices_simulation

        benchmark = self._price_frame("2026-01-01", [1000 + i * 3.0 for i in range(30)])
        index_frames = {
            "BANKING SUBINDEX": self._price_frame("2026-01-01", [500 + i * 2.0 for i in range(30)]),
            "HYDROPOWER INDEX": self._price_frame("2026-01-01", [300 + i for i in range(8)]),
        }

        metrics, points, trails, skipped = run_rrg_indices_simulation(
            index_frames,
            benchmark,
            lookback=5,
            selected_symbols=["BANKING SUBINDEX", "HYDROPOWER INDEX"],
        )

        self.assertEqual(metrics["indices_plotted"], 1)
        self.assertEqual(points[0]["symbol"], "BANKING SUBINDEX")
        self.assertEqual(points[0]["matched_bars"], 30)
        self.assertTrue(trails)
        self.assertEqual(skipped[0]["symbol"], "HYDROPOWER INDEX")
        self.assertIn("Insufficient overlapping data", skipped[0]["reason"])
        # Rotation board: every plotted point lands in exactly one quadrant group.
        self.assertEqual(sum(len(g["points"]) for g in metrics["board"]), 1)
        self.assertIn("read", points[0])

    def test_rrg_heading_reads_direction_over_five_bars(self):
        from core_analysis.services.RGG_Chart import rrg_heading

        rows = pd.DataFrame({
            "RS_Ratio": [100.0, 100.5, 101.0, 101.5, 102.0, 102.5],
            "RS_Momentum": [101.0, 101.0, 100.8, 100.6, 100.4, 100.2],
            "Quadrant": ["Leading"] * 6,
        })
        h = rrg_heading(rows)
        self.assertAlmostEqual(h["heading_dx"], 2.5)
        self.assertAlmostEqual(h["heading_dy"], -0.8)
        self.assertEqual(h["read"], "Losing momentum")   # still right of 100, momentum falling
        self.assertTrue(-90 < h["heading_deg"] < 0)
        self.assertEqual(rrg_heading(rows.head(1))["heading_deg"], None)


class WorkbenchSecurityTests(SimpleTestCase):
    def test_strategy_simulator_lives_inside_technical_analysis(self):
        for tab, section in (("stage_backtest", "advanced"), ("backtest", "strategy"),
                             ("sop_combined", "strategy")):
            html = self.client.get("/workbench/", {"active_tab": tab}).content.decode()
            nav = html.split('<nav class="mi-primary-nav"', 1)[1].split("</nav>", 1)[0]
            self.assertNotIn("Strategy Simulator", nav)
            active = nav.split('class="mi-nav-link active"', 1)[1].split("</a>", 1)[0]
            self.assertIn("Technical Analysis", active)
            self.assertIn(f"nav-section-{section}", html)
            self.assertIn('data-primary-section="strategy"', html)
            self.assertIn('data-primary-section="advanced"', html)

    def test_workbench_routes_redirect_anonymous_users_to_admin_login(self):
        client = Client()
        checks = [
            ("get", "/workbench/"),
            # /dashboard/symbols/ is intentionally public (search boxes on the
            # public analysis desks) — see symbol_autocomplete_view.
            ("post", "/dashboard/process/"),
            ("post", "/dashboard/delete/1/"),
            ("post", "/dashboard/sync/"),
            ("post", "/dashboard/sync-calculate/"),
        ]

        for method, path in checks:
            with self.subTest(path=path):
                response = getattr(client, method)(path)

                self.assertEqual(response.status_code, 302)
                self.assertIn("/admin/login/", response["Location"])


class FakeTechnicalAnalysis:
    @staticmethod
    def sma(series, length):
        values = pd.to_numeric(series, errors="coerce")
        if series.name == "volume":
            return pd.Series(values * 0.5, index=series.index)

        offset = {20: 1.0, 50: 2.0, 200: 3.0}.get(length, 1.0)
        return pd.Series(values - offset, index=series.index)

    @staticmethod
    def rsi(series, length):
        return pd.Series(60.0, index=series.index)

    @staticmethod
    def macd(series, fast, slow, signal):
        line = pd.Series(-1.0, index=series.index)
        if len(line) > 200:
            line.iloc[200:] = 1.0
        signal_line = pd.Series(0.0, index=series.index)
        return pd.DataFrame(
            {
                "MACD": line,
                "MACDh": line - signal_line,
                "MACDs": signal_line,
            },
            index=series.index,
        )

    @staticmethod
    def supertrend(high, low, close, length, multiplier):
        direction = pd.Series(1, index=close.index)
        if len(direction) > 205:
            direction.iloc[205] = -1
        return pd.DataFrame(
            {
                "SUPERT_10_3.0": pd.to_numeric(close, errors="coerce") - 5.0,
                "SUPERTd_10_3.0": direction,
            },
            index=close.index,
        )

    @staticmethod
    def vwap(high, low, close, volume):
        return pd.Series(pd.to_numeric(close, errors="coerce") - 1.0, index=close.index)

    @staticmethod
    def atr(high, low, close, length):
        return pd.Series(2.0, index=close.index)


@unittest.skipIf(market_insights is None, "Django settings unavailable")
class MarketInsightsHeadlineTests(unittest.TestCase):
    def test_payload_prefers_contributor_headline_over_stale_subindex(self):
        stale_subindex = {
            "NepseIndex": {
                "closingIndex": 2731.53,
                "absChange": 3.50,
                "percentageChange": 0.13,
                "highIndex": 2731.53,
                "lowIndex": 2721.40,
                "turnoverValue": 0,
                "businessDate": "2026-06-11",
            }
        }
        live_contributors = {
            "index": {
                "value": 2721.72,
                "change": -6.31,
                "prev_close": 2728.03,
                "pct": -0.23,
            },
            "positive": [],
            "negative": [],
        }
        summary = [{
            "businessDate": "2026-06-12",
            "totalTurnover": 1164469269.88,
            "totalTradedShares": 2524762,
            "totalTransactions": 0,
            "tradedScrips": 0,
        }]

        patches = [
            patch.object(market_insights.cache, "get", return_value=None),
            patch.object(market_insights.cache, "set"),
            patch.object(market_insights, "fetch_live_rows", return_value=None),
            patch.object(market_insights, "fetch_subindices", return_value=stale_subindex),
            patch.object(market_insights, "fetch_market_summary", return_value=summary),
            patch.object(market_insights, "_cached_contributors", return_value=live_contributors),
            patch.object(market_insights, "fetch_top_gainers", return_value=None),
            patch.object(market_insights, "fetch_top_losers", return_value=None),
            patch.object(market_insights, "fetch_top_active", return_value=None),
            patch.object(market_insights, "_sector_map", return_value={}),
            patch.object(market_insights, "_latest_stock_rows", return_value=(date(2026, 6, 11), [])),
            patch.object(market_insights, "_nepse_history", return_value=[]),
            # Pin the clock to the live (pre-3 PM NPT) session so this exercises
            # the feed-driven path regardless of when the suite runs.
            patch.object(market_insights, "_after_market_close", return_value=False),
        ]

        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            payload = market_insights.build_payload(force=True)

        self.assertEqual(payload["as_of"], "2026-06-12")
        self.assertEqual(payload["overview"]["nepse_index"], 2721.72)
        self.assertEqual(payload["overview"]["nepse_change"], -6.31)
        self.assertEqual(payload["overview"]["nepse_pct"], -0.23)
        self.assertEqual(payload["overview"]["turnover"], 1164469269.88)
        self.assertEqual(payload["overview"]["volume"], 2524762)

    def test_subindex_intraday_zero_close_recovers_prev_from_abschange(self):
        # Mid-session the NepseSubIndices feed leaves closingIndex at 0 and
        # computes its own absChange/percentageChange against that 0 — so it
        # reports absChange = -prevClose and percentageChange = -100%. Reading
        # that as the intraday value's move produced a ~5,251 "previous close"
        # (today + yesterday) and a bogus -49.98% headline. The metrics must
        # recover the previous close as -absChange and derive a small real move.
        row = {
            "closingIndex": 0.0,
            "openIndex": 2626.83,
            "highIndex": 2626.83,
            "lowIndex": 2626.83,
            "absChange": -2624.36,       # == -(yesterday's real close)
            "percentageChange": -100.0,
            "turnoverValue": 5927148186.8,
            "businessDate": "2026-09-18",
        }
        m = market_insights._subindex_metrics(row)
        self.assertEqual(round(m["value"], 2), 2626.83)
        self.assertEqual(round(m["value"] - m["change"], 2), 2624.36)  # prev close
        self.assertEqual(round(m["change"], 2), 2.47)
        self.assertAlmostEqual(m["pct"], 0.09, places=2)

    def test_subindex_published_close_is_unchanged(self):
        # A normal settled row (closingIndex > 0) must keep the feed's own values.
        row = {
            "closingIndex": 2624.36,
            "openIndex": 2612.0,
            "highIndex": 2637.58,
            "lowIndex": 2615.69,
            "absChange": 11.93,
            "percentageChange": 0.45,
            "businessDate": "2026-09-17",
        }
        m = market_insights._subindex_metrics(row)
        self.assertEqual(m["value"], 2624.36)
        self.assertEqual(m["change"], 11.93)
        self.assertEqual(m["pct"], 0.45)

    def test_stale_live_feed_falls_back_to_eod_for_stock_widgets(self):
        # The per-scrip live feed serves prior-session quotes (Jun 8) while the
        # official index headline reports the real trading day (Jun 16). The
        # heatmap/breadth must reflect the fresher end-of-day DB rows, not the
        # stale live quotes. Regression for the heatmap showing week-old prices.
        stale_live_rows = [{
            "symbol": "CFCL",
            "securityName": "Central Finance",
            "closePrice": 641.8,
            "previousDayClosePrice": 630.0,
            "openPrice": 630.0,
            "highPrice": 645.0,
            "lowPrice": 628.0,
            "totalTradedQuantity": 1000,
            "totalTradedValue": 641800.0,
            "totalTrades": 50,
            "marketCapitalization": 0.0,
            "businessDate": "2026-06-08",
            "lastUpdatedTime": "2026-06-08 15:00:00",
        }]
        eod_rows = [{
            "symbol": "CFCL",
            "security_name": "Central Finance",
            "open_price": 689.0,
            "high_price": 689.0,
            "low_price": 616.0,
            "close_price": 620.0,
            "previous_close": 659.0,
            "total_traded_quantity": 2000,
            "total_traded_value": 1240000.0,
            "total_trades": 80,
            "market_capitalization": 0.0,
        }]
        live_contributors = {
            "index": {"value": 2699.66, "change": -5.79, "prev_close": 2705.45, "pct": -0.21},
            "positive": [],
            "negative": [],
        }
        summary = [{
            "businessDate": "2026-06-16",
            "totalTurnover": 4047858084.12,
            "totalTradedShares": 100,
            "totalTransactions": 0,
            "tradedScrips": 0,
        }]

        patches = [
            patch.object(market_insights.cache, "get", return_value=None),
            patch.object(market_insights.cache, "set"),
            patch.object(market_insights, "fetch_live_rows", return_value=stale_live_rows),
            patch.object(market_insights, "fetch_subindices", return_value=None),
            patch.object(market_insights, "fetch_market_summary", return_value=summary),
            patch.object(market_insights, "_cached_contributors", return_value=live_contributors),
            patch.object(market_insights, "fetch_top_gainers", return_value=None),
            patch.object(market_insights, "fetch_top_losers", return_value=None),
            patch.object(market_insights, "fetch_top_active", return_value=None),
            patch.object(market_insights, "_sector_map", return_value={"CFCL": "Finance"}),
            patch.object(market_insights, "_latest_stock_rows", return_value=(date(2026, 6, 15), eod_rows)),
            patch.object(market_insights, "_nepse_history", return_value=[]),
            patch.object(market_insights, "_after_market_close", return_value=False),
        ]

        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            payload = market_insights.build_payload(force=True)

        # Stale live feed must not be badged LIVE, and the stock widgets must use EOD.
        self.assertFalse(payload["live"])
        self.assertEqual(payload["source"], "eod")
        cfcl = next(t for t in payload["heatmap"] if t["symbol"] == "CFCL")
        self.assertEqual(cfcl["ltp"], 620.0)      # EOD close, not the stale 641.8
        self.assertEqual(cfcl["pct"], -5.92)      # (620-659)/659, not the stale +1.87

    def test_stale_live_feed_without_official_headline_falls_back_to_eod(self):
        # Contributors still loading and no sub-index feed: there is no official
        # date to compare against. A live feed older than the latest EOD session
        # must still not be badged LIVE (regression: Jun 8 feed shown over Nov 26).
        stale_live_rows = [{
            "symbol": "CFCL", "securityName": "Central Finance",
            "closePrice": 641.8, "previousDayClosePrice": 630.0, "openPrice": 630.0,
            "highPrice": 645.0, "lowPrice": 628.0, "totalTradedQuantity": 1000,
            "totalTradedValue": 641800.0, "totalTrades": 50, "marketCapitalization": 0.0,
            "businessDate": "2026-06-08", "lastUpdatedTime": "2026-06-08 15:00:00",
        }]
        eod_rows = [{
            "symbol": "CFCL", "security_name": "Central Finance",
            "open_price": 689.0, "high_price": 689.0, "low_price": 616.0,
            "close_price": 620.0, "previous_close": 659.0,
            "total_traded_quantity": 2000, "total_traded_value": 1240000.0,
            "total_trades": 80, "market_capitalization": 0.0,
        }]
        patches = [
            patch.object(market_insights.cache, "get", return_value=None),
            patch.object(market_insights.cache, "set"),
            patch.object(market_insights, "fetch_live_rows", return_value=stale_live_rows),
            patch.object(market_insights, "fetch_subindices", return_value=None),
            patch.object(market_insights, "fetch_market_summary", return_value=None),
            patch.object(market_insights, "_cached_contributors", return_value=None),
            patch.object(market_insights, "_refresh_contributors_async"),
            patch.object(market_insights, "fetch_top_gainers", return_value=None),
            patch.object(market_insights, "fetch_top_losers", return_value=None),
            patch.object(market_insights, "fetch_top_active", return_value=None),
            patch.object(market_insights, "_sector_map", return_value={"CFCL": "Finance"}),
            patch.object(market_insights, "_latest_stock_rows", return_value=(date(2026, 11, 26), eod_rows)),
            patch.object(market_insights, "_nepse_history", return_value=[]),
            patch.object(market_insights, "_after_market_close", return_value=False),
        ]
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            payload = market_insights.build_payload(force=True)

        self.assertFalse(payload["live"])
        self.assertEqual(payload["source"], "eod")
        self.assertEqual(payload["as_of"], "2026-11-26")
        self.assertIsNone(payload["live_time"])
        self.assertEqual(payload["breadth"]["declining"], 1)   # EOD 620 < 659
        cfcl = next(t for t in payload["heatmap"] if t["symbol"] == "CFCL")
        self.assertEqual(cfcl["ltp"], 620.0)

    def test_after_close_serves_eod_from_sql_and_skips_live_feeds(self):
        # After 3 PM NPT the dashboard must ignore the intraday live feeds and
        # build the payload from the settled end-of-day DB rows, while kicking
        # off the one-shot background sync exactly once.
        eod_rows = [{
            "symbol": "NABIL",
            "security_name": "Nabil Bank",
            "open_price": 500.0,
            "high_price": 510.0,
            "low_price": 495.0,
            "close_price": 505.0,
            "previous_close": 500.0,
            "total_traded_quantity": 1000,
            "total_traded_value": 505000.0,
            "total_trades": 60,
            "market_capitalization": 0.0,
        }]

        def boom(*a, **k):
            raise AssertionError("a per-scrip live feed was called after market close")

        def contributor_boom(*a, **k):
            raise AssertionError("contributors were fetched synchronously after market close")

        # Contributors have no SQL equivalent, so use the cached feed after the
        # close and refresh it separately; the numeric-widget feeds are not used.
        contrib = {
            "positive": [{"symbol": "NABIL", "points": 1.2}],
            "negative": [],
            # Sector Movers rides on the same contributors feed and must survive.
            "sectors": {"positive": [{"sector": "Banking", "points": 0.8}], "negative": []},
        }

        patches = [
            patch.object(market_insights.cache, "get", return_value=None),
            patch.object(market_insights.cache, "set"),
            patch.object(market_insights, "_after_market_close", return_value=True),
            patch.object(market_insights, "_sector_map", return_value={"NABIL": "Banking"}),
            patch.object(market_insights, "_latest_stock_rows", return_value=(date(2026, 6, 25), eod_rows)),
            patch.object(market_insights, "_nepse_history", return_value=[]),
            patch.object(market_insights, "_greed_history", return_value=[]),
            patch.object(market_insights, "_overview", return_value={}),
            patch.object(market_insights, "_sectors", return_value=[]),
            patch.object(market_insights, "_cached_contributors", return_value=contrib),
            patch.object(market_insights, "fetch_contributors", contributor_boom),
            # The per-scrip / index feeds must NOT be consulted after the close.
            patch.object(market_insights, "fetch_live_rows", boom),
            patch.object(market_insights, "fetch_subindices", boom),
        ]

        with ExitStack() as stack:
            trigger = stack.enter_context(
                patch.object(market_insights, "_maybe_trigger_eod_sync")
            )
            refresh = stack.enter_context(
                patch.object(market_insights, "_refresh_contributors_async")
            )
            for p in patches:
                stack.enter_context(p)
            payload = market_insights.build_payload(force=True)

        self.assertFalse(payload["live"])
        self.assertEqual(payload["source"], "eod")
        self.assertEqual(payload["index_source"], "eod")
        nabil = next(t for t in payload["heatmap"] if t["symbol"] == "NABIL")
        self.assertEqual(nabil["ltp"], 505.0)
        self.assertEqual(nabil["pct"], 1.0)       # (505-500)/500
        # Index Contributors AND Sector Movers stay populated after close.
        self.assertEqual(payload["contributors"]["positive"], contrib["positive"])
        self.assertEqual(payload["contributors"]["sectors"], contrib["sectors"])
        trigger.assert_called_once()
        refresh.assert_called_once()

    def test_after_close_empty_contributor_cache_does_not_block_payload(self):
        eod_rows = [{
            "symbol": "NABIL",
            "security_name": "Nabil Bank",
            "open_price": 500.0,
            "high_price": 510.0,
            "low_price": 495.0,
            "close_price": 505.0,
            "previous_close": 500.0,
            "total_traded_quantity": 1000,
            "total_traded_value": 505000.0,
            "total_trades": 60,
            "market_capitalization": 0.0,
        }]

        def boom(*a, **k):
            raise AssertionError("a live feed was called while building post-close EOD payload")

        patches = [
            patch.object(market_insights.cache, "get", return_value=None),
            patch.object(market_insights.cache, "set"),
            patch.object(market_insights, "_after_market_close", return_value=True),
            patch.object(market_insights, "_sector_map", return_value={"NABIL": "Banking"}),
            patch.object(market_insights, "_latest_stock_rows", return_value=(date(2026, 6, 25), eod_rows)),
            patch.object(market_insights, "_nepse_history", return_value=[]),
            patch.object(market_insights, "_greed_history", return_value=[]),
            patch.object(market_insights, "_overview", return_value={}),
            patch.object(market_insights, "_sectors", return_value=[]),
            patch.object(market_insights, "_cached_contributors", return_value=None),
            patch.object(market_insights, "fetch_contributors", boom),
            patch.object(market_insights, "fetch_live_rows", boom),
            patch.object(market_insights, "fetch_subindices", boom),
        ]

        with ExitStack() as stack:
            trigger = stack.enter_context(
                patch.object(market_insights, "_maybe_trigger_eod_sync")
            )
            refresh = stack.enter_context(
                patch.object(market_insights, "_refresh_contributors_async")
            )
            for p in patches:
                stack.enter_context(p)
            payload = market_insights.build_payload(force=False)

        self.assertFalse(payload["live"])
        self.assertEqual(payload["source"], "eod")
        self.assertEqual(payload["contributors"]["positive"], [])
        self.assertEqual(payload["contributors"]["negative"], [])
        self.assertEqual(payload["contributors"]["sectors"], {"positive": [], "negative": []})
        trigger.assert_called_once()
        refresh.assert_called_once()


@unittest.skipIf(market_insights is None, "Django settings unavailable")
class SubindexComparisonTests(TestCase):
    # Eight consecutive NEPSE sessions (Jun 1–8) anchor the window.
    NEPSE_DATES = [date(2026, 6, d) for d in range(1, 9)]

    @classmethod
    def setUpTestData(cls):
        from core_analysis.models import NepseMarketIndex
        created = datetime(2026, 6, 16, tzinfo=timezone.utc)
        api_id = 0

        def add(sector, bdate, close):
            nonlocal api_id
            api_id += 1
            NepseMarketIndex.objects.create(
                api_id=api_id, business_date=bdate, sector_name=sector,
                open_index=close, high_index=close, low_index=close, close_index=close,
                absolute_change=0, percentage_change=0,
                turnover_values=0, turnover_volume=0, total_transaction=0,
                number_52_weeks_high=close, number_52_weeks_low=close, created_at=created,
            )

        for i, d in enumerate(cls.NEPSE_DATES):
            add("NEPSE INDEX", d, 1000.0 + i * 10)
        # The bucketing is case-insensitive, so store the sub-indices in the DB's
        # mixed case to prove the upper()-keyed match works regardless of casing.
        for i, d in enumerate(cls.NEPSE_DATES):
            add("Banking SubIndex", d, 500.0 + i * 5)
        # A sparser sub-index that only traded on two of the eight sessions.
        add("HydroPower Index", cls.NEPSE_DATES[0], 200.0)
        add("HydroPower Index", cls.NEPSE_DATES[-1], 190.0)

    def test_comparison_aligns_indices_over_window(self):
        from django.core.cache import cache
        cache.clear()  # the function caches per-window; isolate this test
        result = market_insights.subindex_comparison(days=50)

        self.assertEqual(result["start"], "2026-06-01")
        self.assertEqual(result["sessions"], 8)  # all eight NEPSE dates
        labels = {s["label"]: s for s in result["series"]}
        self.assertEqual(set(labels), {"NEPSE", "Banking", "Hydropower"})

        nepse = labels["NEPSE"]["points"]
        self.assertEqual(nepse[0], ["2026-06-01", 1000.0])  # raw closes, oldest first
        self.assertEqual(nepse[-1], ["2026-06-08", 1070.0])
        # Sparser sub-index keeps only the sessions it actually traded.
        self.assertEqual(len(labels["Hydropower"]["points"]), 2)

    def test_comparison_window_limits_to_recent_sessions(self):
        from django.core.cache import cache
        cache.clear()
        result = market_insights.subindex_comparison(days=5)
        # Window = the most recent 5 NEPSE sessions (Jun 4–8).
        self.assertEqual(result["start"], "2026-06-04")
        self.assertEqual(result["sessions"], 5)
        nepse = next(s for s in result["series"] if s["label"] == "NEPSE")["points"]
        self.assertEqual([p[0] for p in nepse], ["2026-06-04", "2026-06-05", "2026-06-06", "2026-06-07", "2026-06-08"])


@unittest.skipIf(nepse_contributors is None, "Django settings unavailable")
class NepseContributorsParserTests(unittest.TestCase):
    def test_sector_view_parser_extracts_top_gainers_and_losers(self):
        html = """
        <div class="pill-stream">
          <div class="stream-title up">▲ Top Gainers</div>
          <div class="pill up"><span>Investment</span><span class="pill-pts">+0.50</span></div>
          <div class="pill up"><span>Finance</span><span class="pill-pts">+0.18</span></div>
        </div>
        <div class="pill-stream">
          <div class="stream-title down">▼ Top Losers</div>
          <div class="pill down"><span>Microfinance</span><span class="pill-pts">-0.94</span></div>
          <div class="pill down"><span>Commercial Banks</span><span class="pill-pts">-0.74</span></div>
        </div>
        """

        movers = nepse_contributors._parse_sector_movers(html)

        self.assertEqual(movers["positive"][0], {"sector": "Investment", "points": 0.5})
        self.assertEqual(movers["positive"][1], {"sector": "Finance", "points": 0.18})
        self.assertEqual(movers["negative"][0], {"sector": "Microfinance", "points": -0.94})
        self.assertEqual(movers["negative"][1], {"sector": "Commercial Banks", "points": -0.74})


@unittest.skipIf(broker_analytics is None, "Django settings unavailable")
class BrokerFlowRadarTests(SimpleTestCase):
    def test_persistence_hhi_uses_populated_side_when_buy_counterparty_is_incomplete(self):
        agg = {
            "dates": ["2026-07-09"],
            "buy": {"NABIL": {1: [10.0, 1_000.0]}},
            "sell": {
                "NABIL": {
                    2: [40.0, 4_000.0],
                    3: [60.0, 6_000.0],
                }
            },
            "sector": {"NABIL": "Commercial Banks"},
        }

        with (
            patch.object(broker_analytics, "_window_aggregate", return_value=agg),
            patch.object(broker_analytics, "get_day_aggregate", return_value=agg),
        ):
            result = broker_analytics.broker_persistence([2])

        row = result["rows"][0]
        self.assertEqual(row["side"], "sell")
        self.assertEqual(row["hhi"], 5200)
        self.assertEqual(row["dominant"], {"broker": 3, "pct": 60.0})

    def test_favorites_summary_covers_full_desk_not_only_top_ten_rows(self):
        buy = {
            f"S{i}": {1: [float(i), float(i * 100)]}
            for i in range(1, 13)
        }
        agg = {"dates": ["2026-07-09"], "buy": buy, "sell": {}, "sector": {}}

        with patch.object(broker_analytics, "_window_aggregate", return_value=agg):
            result = broker_analytics.broker_favorites([1])

        self.assertEqual(len(result["buy"]), 10)
        self.assertEqual(result["summary"]["buy_stocks"], 12)
        self.assertEqual(result["summary"]["stocks_touched"], 12)
        self.assertEqual(result["summary"]["buy_amount"], 7_800.0)

    def test_side_percentages_use_each_sides_own_total_when_counterparty_is_missing(self):
        agg = {
            "dates": ["2026-07-09"],
            "buy": {"NABIL": {1: [100.0, 10_000.0]}},
            "sell": {"NABIL": {2: [40.0, 4_000.0]}},
            "sector": {"NABIL": "Commercial Banks"},
        }

        with patch.object(broker_analytics, "_window_aggregate", return_value=agg):
            stock = broker_analytics.stock_wise("NABIL")
            hot = broker_analytics.hotstocks()

        self.assertEqual(stock["buy"][0]["pct"], 100.0)
        self.assertEqual(stock["sell"][0]["pct"], 100.0)
        self.assertEqual(hot["rows"][0]["top_buy"]["pct"], 100.0)
        self.assertEqual(hot["rows"][0]["top_sell"]["pct"], 100.0)

    def test_broker_flow_radar_ranks_and_labels_flow(self):
        agg = {
            "dates": ["2026-06-19"],
            "buy": {
                "AAA": {1: [100, 1000.0], 2: [20, 300.0]},
                "BBB": {1: [10, 200.0], 3: [50, 500.0]},
            },
            "sell": {
                "AAA": {1: [30, 450.0], 2: [50, 800.0]},
                "CCC": {2: [20, 700.0], 3: [10, 150.0]},
            },
            "sector": {},
        }

        with patch.object(broker_analytics, "_window_aggregate", return_value=agg):
            result = broker_analytics.broker_flow_radar()

        rows = result["rows"]
        self.assertTrue(result["ok"])
        self.assertEqual([row["broker"] for row in rows], [2, 1, 3])
        self.assertEqual(rows[0]["total_amount"], 1800.0)
        self.assertEqual(rows[0]["difference"], -1200.0)
        self.assertEqual(rows[0]["matching_amount"], 300.0)
        self.assertEqual(rows[0]["stance"], "Distributing")
        self.assertEqual(rows[1]["stance"], "Accumulating")


class FundaSyncNewFiscalYearTests(SimpleTestCase):
    def _fybs(self, fy, existing=None, newest=("2025/26", 99)):
        from core_analysis.models import FinancialStatement
        from core_analysis.services.funda_financials import _fybs_for

        with patch.object(FinancialStatement, "objects") as objects:
            objects.filter.return_value.values_list.return_value.first.return_value = existing
            objects.order_by.return_value.values_list.return_value.first.return_value = newest
            return _fybs_for(fy)

    def test_existing_year_reuses_its_id(self):
        self.assertEqual(self._fybs("2024/25", existing=98), 98)

    def test_first_row_of_a_new_year_gets_the_next_id(self):
        self.assertEqual(self._fybs("2026/27"), 100)

    def test_garbage_or_far_future_year_is_refused(self):
        for fy in ("", "garbage", "2099/00", "2020/21"):
            with self.subTest(fy=fy):
                self.assertIsNone(self._fybs(fy))


class FundaSectorPanelTests(TestCase):
    def _companies(self):
        from core_analysis.services import funda_financials

        with patch.object(funda_financials, "sector_symbols", return_value=["AAA", "BBB", "CCC", "DDD"]):
            response = self.client.get(reverse("stock360_funda_sector"), {"sector": "Hydro Power"})
        return {c["symbol"]: c["synced"] for c in response.json()["companies"]}

    def test_funds_filed_under_an_equity_sector_are_dropped(self):
        from core_analysis.models import MutualFundNav
        from core_analysis.services import funda_financials

        MutualFundNav.objects.create(symbol="LSH12", nav_period="2026-10")
        with patch.object(funda_financials, "sector_symbols", return_value=["ADBL", "LSH12", "NABIL"]):
            response = self.client.get(reverse("stock360_funda_sector"), {"sector": "Commercial Banks"})
        self.assertEqual([c["symbol"] for c in response.json()["companies"]], ["ADBL", "NABIL"])

    def test_old_quarter_or_old_check_is_pending_not_synced(self):
        from django.utils import timezone as dj_tz

        from core_analysis.models import FundaFundamentalSnapshot as Snap

        for sym, period, age_days in (("AAA", "2026/27 Q1", 2), ("BBB", "2025/26 Q4", 2),
                                      ("CCC", "2025/26 Q4", 0)):
            Snap.objects.create(symbol=sym, period="2025/26 Q4", latest_period=period)
            Snap.objects.filter(symbol=sym).update(
                synced_at=dj_tz.now() - timedelta(days=age_days))

        self.assertEqual(self._companies(), {
            "AAA": True,    # holds the newest quarter
            "BBB": False,   # behind the market: a new report may be out
            "CCC": True,    # behind, but checked today
            "DDD": False,   # never synced
        })


class FloorSheetCsvExportTests(SimpleTestCase):
    def test_floor_sheet_csv_streams_every_row_without_the_page_cap(self):
        from core_analysis.services import nepse_reports as nr

        rows = ({"sn": i, "date": "2026-10-30", "contract": str(i), "symbol": "NABIL",
                 "buyer": "1", "seller": "2", "qty": 10, "rate": 1.0, "amount": 10.0,
                 "time": "11:00:00"} for i in range(1, 70_001))
        with patch.object(nr, "floor_sheet_export_rows", return_value=(date(2026, 10, 30), rows)):
            response = self.client.get(
                reverse("nepse_data_export", args=["floor-sheet"]),
                {"format": "csv", "date": "2026-10-30"},
            )
            lines = b"".join(response.streaming_content).decode("utf-8-sig").splitlines()

        self.assertEqual(response.status_code, 200)
        self.assertIn("floor-sheet_2026-10-30.csv", response["Content-Disposition"])
        self.assertEqual(len(lines), 70_001)  # header + every row, past the 60k page cap


class MarketCloseSyncIndexTests(SimpleTestCase):
    def test_complete_prices_with_missing_indices_syncs_only_indices(self):
        from io import StringIO

        from core_analysis.management.commands import market_close_sync as mcs

        status = {
            "price_rows": 354, "prev_rows": 351, "price_ok": True,
            "expected": 100, "floor_rows": 100, "coverage": 1.0, "floor_ok": True,
            "index_rows": 0, "index_ok": False,
        }
        wednesday = datetime(2026, 10, 14, 10, 0, tzinfo=timezone.utc)
        cmd = mcs.Command(stdout=StringIO(), stderr=StringIO())
        with (
            patch.object(mcs.timezone, "now", return_value=wednesday),
            patch.object(mcs.Command, "_status", return_value=status),
            patch.object(mcs.Command, "_run", return_value=("x", True, None)) as run,
            patch.object(mcs.Command, "_warm_caches"),
            patch.object(mcs.Command, "_snapshot_ad_scores"),
        ):
            cmd.handle(date="2026-10-14", force=False, floorsheet_only=False,
                       price_only=False, with_adjustments=True, revision_window=5,
                       verify=False, no_hf_push=True)   # never upload to Hugging Face from a test

        called = [c.args[1] for c in run.call_args_list]
        self.assertEqual(called, ["sync_nepse_data", "sync_market_cap", "sync_calendar", "build_saved_results"])
        self.assertEqual(run.call_args_list[0].kwargs["source"], "indices")


class MarketSummaryAndProfileTests(SimpleTestCase):
    AGG = {
        "dates": ["2026-06-19"],
        "buy": {
            "AAA": {1: [100, 1000.0], 2: [20, 300.0]},
            "BBB": {1: [10, 200.0], 3: [50, 500.0]},
        },
        "sell": {
            "AAA": {1: [30, 450.0], 2: [50, 800.0]},
            "CCC": {2: [20, 700.0], 3: [10, 150.0]},
        },
        "sector": {"AAA": "Hydro Power", "BBB": "Commercial Banks", "CCC": "Hydro Power"},
    }

    def _patched(self):
        from contextlib import ExitStack
        stack = ExitStack()
        stack.enter_context(patch.object(broker_analytics, "_window_aggregate", return_value=self.AGG))
        stack.enter_context(patch.object(broker_analytics, "get_latest_trading_date", return_value="2026-06-19"))
        stack.enter_context(patch.object(broker_analytics, "get_day_aggregate", return_value=self.AGG))
        stack.enter_context(patch.object(broker_analytics, "broker_names", return_value={"1": "One", "2": "Two"}))
        return stack

    def test_market_summary_kpis_rankings_and_pairs(self):
        with self._patched():
            d = broker_analytics.market_summary()

        k = d["kpis"]
        # Market turnover = sum of buying only (each trade has one buyer).
        self.assertEqual(k["market_turnover"], 2000.0)
        self.assertEqual(k["active_brokers"], 3)
        self.assertEqual(k["net_buying_brokers"], 2)   # brokers 1 (+750) and 3 (+350)
        self.assertEqual(k["net_selling_brokers"], 1)  # broker 2 (-1200)
        self.assertEqual(k["stocks_traded"], 3)
        self.assertEqual([r["broker"] for r in d["top_net_buyers"]], [1, 3])
        self.assertEqual(d["top_net_sellers"][0]["net_amount"], -1200.0)
        self.assertEqual(d["top_turnover"][0]["broker"], 2)
        acc = d["biggest_accumulations"][0]
        self.assertEqual((acc["broker"], acc["symbol"], acc["net_amount"]), (1, "AAA", 550.0))
        self.assertEqual(acc["avg_buy"], 10.0)
        rel = d["biggest_releases"][0]
        self.assertEqual((rel["broker"], rel["symbol"], rel["net_amount"]), (2, "CCC", -700.0))

    def test_broker_profile_book(self):
        with self._patched():
            d = broker_analytics.broker_profile("2")

        s = d["summary"]
        self.assertEqual((s["buy_amount"], s["sell_amount"], s["net_amount"]), (300.0, 1500.0, -1200.0))
        self.assertEqual((s["stocks_traded"], s["net_bought"], s["net_sold"]), (2, 0, 2))
        self.assertEqual((s["rank"], s["rank_of"]), (1, 3))
        self.assertEqual(d["latest_rank"]["rank"], 1)
        self.assertEqual([r["symbol"] for r in d["top_release"]], ["CCC", "AAA"])
        self.assertEqual(d["top_accumulation"], [])
        self.assertEqual(d["sectors"], [{"sector": "Hydro Power", "net_amount": -1200.0, "turnover": 1800.0}])
        self.assertEqual(d["top_release"][1]["avg_sell"], 16.0)

    def test_profile_api_requires_exactly_one_broker(self):
        for params in ({}, {"broker": "1,2"}, {"broker": "x"}):
            with self.subTest(params=params):
                response = self.client.get(reverse("broker_profile_api"), params)
                self.assertEqual(response.status_code, 400)

    def test_summary_api_rejects_unknown_range(self):
        response = self.client.get(reverse("market_summary_api"), {"range": "yesterday"})
        self.assertEqual(response.status_code, 400)


class FloorsheetEndpointValidationTests(SimpleTestCase):
    def test_frontend_escapes_upstream_labels_before_html_rendering(self):
        from pathlib import Path

        source = (
            Path(__file__).parent
            / "static"
            / "core_analysis"
            / "js"
            / "floorsheet-brokers.js"
        ).read_text(encoding="utf-8")

        for fragment in (
            "esc(r.broker_name",
            "esc(r.symbol)",
            "esc(r.sector)",
            "esc(cell.getAttribute(\"data-sym\"))",
        ):
            self.assertIn(fragment, source)

    def test_valid_dashboard_query_is_normalized_before_service_call(self):
        with patch(
            "core_analysis.broker_views.ba.broker_favorites",
            return_value={"ok": True, "buy": [], "sell": []},
        ) as builder:
            response = self.client.get(
                reverse("broker_favorites_api"),
                {
                    "brokers": "2, 2, 5",
                    "view": "turnover",
                    "range": "custom",
                    "start_date": "2026-07-01",
                    "end_date": "2026-07-09",
                },
            )

        self.assertEqual(response.status_code, 200)
        builder.assert_called_once_with(
            [2, 5],
            view="turnover",
            range_key="custom",
            start="2026-07-01",
            end="2026-07-09",
        )

    def test_dashboard_apis_reject_malformed_or_runaway_queries(self):
        too_many = ",".join(str(i) for i in range(1, 202))
        cases = [
            ("broker_favorites_api", {"brokers": "1,not-a-broker"}),
            ("broker_favorites_api", {"brokers": too_many}),
            ("stock_wise_api", {"symbol": "<script>"}),
            ("hotstocks_api", {"view": "money"}),
            ("net_holding_api", {"brokers": "1", "exclude_mf": "perhaps"}),
            ("broker_flow_radar_api", {"range": "yesterday"}),
            ("broker_flow_radar_api", {"range": "custom", "start_date": "2026-07-01"}),
            (
                "broker_flow_radar_api",
                {"range": "custom", "start_date": "2026-07-10", "end_date": "2026-07-01"},
            ),
            (
                "broker_flow_radar_api",
                {"range": "custom", "start_date": "2025-01-01", "end_date": "2026-07-01"},
            ),
            ("broker_persistence_api", {"brokers": "1", "lookback": "5y"}),
        ]

        for route_name, params in cases:
            with self.subTest(route=route_name, params=params):
                response = self.client.get(reverse(route_name), params)
                self.assertEqual(response.status_code, 400)
                self.assertFalse(response.json()["ok"])

    def test_raw_floorsheet_api_requires_a_bounded_indexed_slice(self):
        cases = [
            {},
            {"date_from": "2026-07-01"},
            {"date_from": "2026-07-10", "date_to": "2026-07-01"},
            {"date_from": "2026-05-01", "date_to": "2026-07-01"},
            {"symbol": "<script>"},
        ]

        for params in cases:
            with self.subTest(params=params):
                response = self.client.get("/api/v1/floorsheet/", params)
                self.assertEqual(response.status_code, 400)


class FloorsheetSyncSecurityTests(SimpleTestCase):
    def test_valid_sync_row_is_normalized_without_database_write_in_dry_run(self):
        from io import StringIO

        from core_analysis.management.commands.sync_floorsheet import Command

        payload = {
            "results": [
                {
                    "id": "1",
                    "calculation_date": "2026-07-09",
                    "stock_symbol": " nabil ",
                    "contract_no": "C-1",
                    "sector": "Commercial Banks",
                    "buyer": "1",
                    "seller": "2",
                    "quantity": "1,000",
                    "rate": "500.25",
                    "amount": "500,250",
                }
            ]
        }
        with patch(
            "core_analysis.management.commands.sync_floorsheet._fetch_page",
            return_value=(payload, None),
        ), patch(
            "core_analysis.management.commands.sync_floorsheet.NepseFloorsheet"
        ) as floorsheet_model:
            command = Command()
            command.stdout = StringIO()
            processed, skipped = command._sync_one_day(
                Mock(),
                "https://trusted.example",
                date(2026, 7, 9),
                page_size=100,
                batch_size=100,
                max_pages=None,
                dry_run=True,
            )

        self.assertEqual((processed, skipped), (1, 0))
        floorsheet_model.assert_called_once()
        kwargs = floorsheet_model.call_args.kwargs
        self.assertEqual(kwargs["stock_symbol"], "NABIL")
        self.assertEqual(kwargs["quantity"], 1000)

    def test_host_override_repoints_only_links_built_from_the_override_host(self):
        from django.core.management.base import CommandError

        from core_analysis.management.commands.sync_floorsheet import _fetch_page

        def fetch(next_link):
            response = Mock()
            response.status_code = 200
            response.url = "http://192.168.1.100:3000/api/floorsheet/?page=1"
            response.headers = {}
            response.json.return_value = {"results": [], "next": next_link}
            session = Mock()
            session.get.return_value = response
            return _fetch_page(session, response.url, allowed_origin="http://192.168.1.100:3000")

        with patch.dict(os.environ, {"NEPSE_API_HOST_HEADER": "localhost"}):
            _payload, next_url = fetch("http://localhost/api/floorsheet/?page=2")
            self.assertEqual(next_url, "http://192.168.1.100:3000/api/floorsheet/?page=2")
            with self.assertRaisesRegex(CommandError, "cross-origin"):
                fetch("https://attacker.example/steal-credentials")

    def test_pagination_refuses_cross_origin_next_url(self):
        from django.core.management.base import CommandError

        from core_analysis.management.commands.sync_floorsheet import _fetch_page

        response = Mock()
        response.status_code = 200
        response.url = "https://trusted.example/api/floorsheet/?page=1"
        response.headers = {}
        response.json.return_value = {
            "results": [],
            "next": "https://attacker.example/steal-credentials",
        }
        session = Mock()
        session.get.return_value = response

        with self.assertRaisesRegex(CommandError, "cross-origin"):
            _fetch_page(
                session,
                response.url,
                allowed_origin="https://trusted.example",
            )

        session.get.assert_called_once_with(
            response.url, timeout=30, allow_redirects=False
        )

    def test_numeric_cleaners_reject_fractional_nonfinite_and_out_of_range_values(self):
        from decimal import Decimal

        from core_analysis.management.commands.sync_floorsheet import (
            _clean_decimal,
            _clean_int,
        )

        self.assertIsNone(_clean_int("1.5"))
        self.assertIsNone(_clean_int("Infinity"))
        self.assertIsNone(_clean_int("0", minimum=1))
        self.assertEqual(_clean_int("1,234", minimum=1), 1234)
        self.assertIsNone(
            _clean_decimal("NaN", default=None, minimum=Decimal("0"))
        )
        self.assertIsNone(
            _clean_decimal("-1", default=None, minimum=Decimal("0"))
        )

    def test_sync_rejects_wrong_day_rows_and_pagination_loops(self):
        from django.core.management.base import CommandError

        from core_analysis.management.commands.sync_floorsheet import Command

        day = date(2026, 7, 9)
        payload = {
            "results": [
                {
                    "id": 1,
                    "calculation_date": "2026-07-08",
                    "stock_symbol": "NABIL",
                    "buyer": 1,
                    "seller": 2,
                    "quantity": 10,
                }
            ]
        }
        same_url = "https://trusted.example/api/floorsheet/?page=1"
        with patch(
            "core_analysis.management.commands.sync_floorsheet._fetch_page",
            return_value=(payload, same_url),
        ), patch(
            "core_analysis.management.commands.sync_floorsheet.NepseFloorsheet"
        ) as floorsheet_model:
            with self.assertRaisesRegex(CommandError, "pagination loop"):
                Command()._sync_one_day(
                    Mock(),
                    "https://trusted.example",
                    day,
                    page_size=100,
                    batch_size=100,
                    max_pages=None,
                    dry_run=True,
                )
        floorsheet_model.assert_not_called()


class FloorsheetSyncViewTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user(
            username="floorsheet-admin", password="StrongPass123!", is_staff=True
        )
        self.client.force_login(self.staff)

    def test_web_sync_rejects_reversed_and_oversized_ranges_before_running_command(self):
        cases = [
            {"from_date": "2026-07-10", "to_date": "2026-07-01"},
            {"from_date": "2025-01-01", "to_date": "2026-07-01"},
        ]

        with patch("core_analysis.views.call_command") as call_command:
            for payload in cases:
                with self.subTest(payload=payload):
                    response = self.client.post(reverse("trigger_floorsheet_sync"), payload)
                    self.assertRedirects(
                        response,
                        reverse("crud_dashboard"),
                        fetch_redirect_response=False,
                    )

        call_command.assert_not_called()


def make_price_frame(close_values):
    dates = pd.date_range("2025-01-01", periods=len(close_values), freq="D")
    close = pd.Series(close_values, dtype=float)
    return pd.DataFrame(
        {
            "business_date": dates,
            "open_price_adj": close,
            "high_price_adj": close + 1.0,
            "low_price_adj": close - 1.0,
            "close_price_adj": close,
            "volume": 1000.0,
        }
    )


class IMMScoringTests(unittest.TestCase):
    def test_generate_sell_signal_tolerates_missing_atr_stop(self):
        df = pd.DataFrame(
            {
                "close_price_adj": [100.0, 99.0],
                "SMA_20": [95.0, 100.0],
                "RSI_14": [60.0, 60.0],
                "MACD_line": [1.0, 1.0],
                "MACD_signal": [0.0, 0.0],
                "supertrend_bullish": [True, False],
            }
        )

        sell_signal = IMM.generate_sell_signal(df)

        self.assertFalse(bool(sell_signal.iloc[0]))
        self.assertTrue(bool(sell_signal.iloc[1]))

    def test_position_builder_sells_on_atr_stop_and_resets_after_exit(self):
        df = pd.DataFrame(
            {
                "close_price_adj": [100.0, 105.0, 103.0, 99.0, 101.0, 102.0],
                "ATR": [2.0] * 6,
                "SMA_20": [90.0, 90.0, 90.0, 100.0, 90.0, 90.0],
                "RSI_14": [60.0] * 6,
                "MACD_line": [1.0] * 6,
                "MACD_signal": [0.0] * 6,
                "supertrend_bullish": [True, True, True, False, True, True],
            }
        )
        raw_buy = pd.Series([True, True, False, False, True, False])

        buy_signal, sell_signal, stop = IMM._build_position_signals_with_atr_stop(
            df,
            raw_buy,
            multiplier=2.0,
        )

        self.assertEqual(buy_signal[buy_signal].index.tolist(), [0, 4])
        self.assertEqual(sell_signal[sell_signal].index.tolist(), [3])
        self.assertEqual(stop.iloc[1], 101.0)
        self.assertEqual(stop.iloc[3], 101.0)
        self.assertEqual(stop.iloc[4], 97.0)

    def test_run_imm_scoring_system_returns_stop_aware_sell_event(self):
        stock_close = np.arange(100.0, 310.0)
        stock_close[205:] = stock_close[205:] - 80.0
        nepse_close = np.arange(1000.0, 1210.0)

        stock_df = make_price_frame(stock_close)
        nepse_df = make_price_frame(nepse_close)

        with patch.object(IMM, "ta", FakeTechnicalAnalysis):
            metrics, output = IMM.run_imm_scoring_system(stock_df, nepse_df)

        self.assertNotIn("error", metrics)
        self.assertEqual(metrics["buy_count"], 1)
        self.assertEqual(metrics["sell_count"], 1)
        self.assertTrue(bool(output.loc[200, "buy_signal"]))
        self.assertTrue(bool(output.loc[205, "sell_signal"]))
        self.assertTrue(pd.isna(output.loc[206, "atr_trailing_stop"]))


class MSVStrategyTests(unittest.TestCase):
    @unittest.skipIf(msv_strategy.ta is None, "pandas_ta unavailable")
    def test_msv_vwap_works_with_standard_business_date_column(self):
        close_values = np.arange(100.0, 180.0)
        stock_df = make_price_frame(close_values)

        metrics, trades, output = msv_strategy.run_msv_long_only_simulation(stock_df)

        self.assertNotIn("error", metrics)
        self.assertEqual(len(output), len(stock_df))
        self.assertFalse(output["VWAP"].isna().all())


class SupportResistanceTests(unittest.TestCase):
    def _sample_support_resistance_frame(self):
        return pd.DataFrame(
            {
                "business_date": pd.to_datetime(["2025-06-01", "2025-06-02"]),
                "high_price_adj": [29.20, 28.64],
                "low_price_adj": [28.70, 28.01],
                "close_price_adj": [28.99, 28.17],
                "price_source": ["Adjusted", "Adjusted"],
            }
        )

    def test_support_resistance_pivots_match_standard_formula(self):
        df = self._sample_support_resistance_frame()

        metrics, rows = run_support_resistance_analysis(df, symbol="KGC")
        levels_by_label = {
            label: row["price"]
            for row in rows
            for label in row["level_names"]
        }

        self.assertNotIn("error", metrics)
        self.assertEqual(metrics["pivot"], 28.27)
        self.assertEqual(levels_by_label["Pivot Point 1st Resistance Point"], 28.54)
        self.assertEqual(levels_by_label["Pivot Point 2nd Level Resistance"], 28.90)
        self.assertEqual(levels_by_label["Pivot Point 3rd Level Resistance"], 29.17)
        self.assertEqual(levels_by_label["Pivot Point 1st Support Point"], 27.91)
        self.assertEqual(levels_by_label["Pivot Point 2nd Support Point"], 27.64)
        self.assertEqual(levels_by_label["Pivot Point 3rd Support Point"], 27.28)
        self.assertEqual(len(metrics["simple_level_rows"]), 8)
        self.assertEqual(metrics["simple_level_rows"][-1]["basis"], "Pivot S1/S2/R1/R2")

    def test_support_resistance_honors_selected_level_families(self):
        df = self._sample_support_resistance_frame()

        metrics, rows = run_support_resistance_analysis(
            df,
            symbol="KGC",
            enabled_families=["hlc"],
        )
        labels = {
            label
            for row in rows
            for label in row["level_names"]
        }

        self.assertEqual(metrics["enabled_families"], ["hlc"])
        self.assertIn("High", labels)
        self.assertIn("Low", labels)
        self.assertNotIn("Pivot Point", labels)

    def test_nearest_headline_levels_use_confluence(self):
        df = pd.DataFrame(
            {
                "business_date": pd.to_datetime(["2025-06-01", "2025-06-02", "2025-06-03"]),
                "open_price_adj": [90.0, 118.0, 101.0],
                "high_price_adj": [120.0, 116.0, 105.0],
                "low_price_adj": [80.0, 96.0, 95.0],
                "close_price_adj": [118.0, 102.0, 100.0],
                "volume": [1000, 1200, 900],
            }
        )

        metrics, _ = run_support_resistance_analysis(df, symbol="BB")

        # Headline cards now use the confluence engine (real reaction levels with
        # >= 2 agreeing methods), not the raw Bollinger band.
        self.assertEqual(metrics["nearest_level_basis"], "Confluence")
        self.assertEqual(metrics["nearest_resistance"]["basis"], "Confluence")
        self.assertEqual(metrics["nearest_support"]["basis"], "Confluence")
        self.assertGreaterEqual(metrics["nearest_resistance"]["method_count"], 2)
        self.assertGreaterEqual(metrics["nearest_support"]["method_count"], 2)
        self.assertGreaterEqual(metrics["nearest_resistance"]["price"], metrics["latest_price"])
        self.assertLessEqual(metrics["nearest_support"]["price"], metrics["latest_price"])
        # Bollinger bands are still computed and exposed as a reference.
        self.assertIn("middle_band", metrics["bollinger_bands"])


class AdvancedMarketStructureTests(unittest.TestCase):
    def test_advanced_market_structure_runs_on_dummy_ohlcv(self):
        df = generate_dummy_ohlcv(rows=180, seed=7)

        metrics = run_advanced_market_structure_analysis(df, symbol="DUMMY", fractal_window=5)

        self.assertNotIn("error", metrics)
        self.assertEqual(metrics["symbol"], "DUMMY")
        self.assertGreater(metrics["pivot_count"], 0)
        self.assertIn("density_zones", metrics)
        self.assertIn("profile", metrics)
        self.assertIn("chart", metrics)
        self.assertGreater(len(metrics["chart"]["candles"]), 0)

    def test_advanced_market_structure_rejects_short_data(self):
        df = generate_dummy_ohlcv(rows=8, seed=7)

        metrics = run_advanced_market_structure_analysis(df, symbol="SHORT", fractal_window=5)

        self.assertIn("error", metrics)


class InstitutionalAnalysisTests(unittest.TestCase):
    def test_institutional_analysis_returns_exact_framework_table_contract(self):
        df = generate_dummy_ohlcv(rows=160, seed=11)
        support_metrics, _ = run_support_resistance_analysis(df)
        advanced_metrics = run_advanced_market_structure_analysis(df, symbol="DUMMY", fractal_window=5)

        rows = build_institutional_analysis_rows(support_metrics, advanced_metrics)

        # 9 framework systems plus the appended "Institutional Consensus" row.
        self.assertEqual(len(rows), 10)
        self.assertEqual(rows[-1]["system"], "Institutional Consensus")
        # Keys are lowercase snake_case to match the template ({{ row.system }}).
        for row in rows:
            self.assertIn("system", row)
            self.assertIn("institutional_logic", row)
            self.assertIn("price_sentiment", row)
            self.assertIn("status", row)
            self.assertTrue(row["system"])
            self.assertTrue(row["institutional_logic"])
            self.assertTrue(row["price_sentiment"])
            self.assertTrue(row["status"])


class MutualFundFlowsTests(TestCase):
    """Month-over-month holding-change engine (services/mutual_fund_flows)."""

    def _pf(self, symbol, period):
        from core_analysis.models import MutualFundPortfolio
        return MutualFundPortfolio.objects.create(symbol=symbol, period=period,
                                                  equity_value=0)

    def _hold(self, pf, script, kitta):
        from core_analysis.models import MutualFundHolding
        MutualFundHolding.objects.create(portfolio=pf, script=script,
                                         kitta=Decimal(kitta))

    def setUp(self):
        # Three consecutive months + one far-earlier month to exercise the
        # calendar-gap guard. F1 files all four; F2 files only the last two.
        self.p_gap = "Ashadh 2081"       # 12 months before the run
        self.p1 = "Baishakh 2083"        # month index 1
        self.p2 = "Jestha 2083"          # 2
        self.p3 = "Ashadh 2083"          # 3

        # F1: X 100 -> 150 (add) -> absent (exit).  Y absent -> 200 (new) -> 200 (hold).
        f1g = self._pf("F1", self.p_gap); self._hold(f1g, "X", 999)  # far month
        f1a = self._pf("F1", self.p1); self._hold(f1a, "X", 100)
        f1b = self._pf("F1", self.p2); self._hold(f1b, "X", 150); self._hold(f1b, "Y", 200)
        f1c = self._pf("F1", self.p3); self._hold(f1c, "Y", 200)   # X absent -> exit

        # F2: files only p2, p3.  X 50 -> 80 (add).  p1 for F2 is "did not file".
        f2b = self._pf("F2", self.p2); self._hold(f2b, "X", 50)
        f2c = self._pf("F2", self.p3); self._hold(f2c, "X", 80)

    def test_trail_classifies_new_add_exit_and_guards_gap(self):
        from core_analysis.services import mutual_fund_flows as flows
        tr = flows.fund_company_trail("F1", "X", 12)
        self.assertTrue(tr["ok"])
        by = {s["period"]: s for s in tr["steps"]}
        # Far month has no adjacent predecessor -> no delta (gap guard).
        self.assertIsNone(by[self.p_gap]["delta"])
        # p1 sits right after a 12-month gap, so still no month-on-month delta.
        self.assertIsNone(by[self.p1]["delta"])
        self.assertEqual(by[self.p2]["action"], "add")
        self.assertEqual(by[self.p2]["delta"], 50.0)
        self.assertEqual(by[self.p3]["action"], "exit")     # filed, no longer holds
        self.assertEqual(by[self.p3]["delta"], -150.0)

    def test_not_filed_month_is_nodata_not_a_sale(self):
        from core_analysis.services import mutual_fund_flows as flows
        tr = flows.fund_company_trail("F2", "X", 12)
        by = {s["period"]: s for s in tr["steps"]}
        # F2 never filed p1 -> the p2 step has no valid predecessor here either,
        # so its first real move is p2->p3.
        self.assertEqual(by[self.p1]["action"], "nodata")
        self.assertIsNone(by[self.p1]["kitta"])             # unknown, not zero
        self.assertEqual(by[self.p3]["action"], "add")
        self.assertEqual(by[self.p3]["delta"], 30.0)

    def test_company_flows_nets_across_funds(self):
        from core_analysis.services import mutual_fund_flows as flows
        cf = flows.company_flows(12)
        self.assertTrue(cf["ok"])
        rows = {r["script"]: r for r in cf["rows"]}
        # X net = F1(150-100)+(0-150) + F2(80-50) = -100 + 30 = -70
        self.assertEqual(rows["X"]["net_kitta"], -70.0)
        # Y net = F1(200-0)+(200-200) = +200
        self.assertEqual(rows["Y"]["net_kitta"], 200.0)
        # Ranked by net accumulation, so Y (accumulated) ranks above X (net sold).
        self.assertLess([r["script"] for r in cf["rows"]].index("Y"),
                        [r["script"] for r in cf["rows"]].index("X"))

    def test_fund_activity_summarizes_latest_month(self):
        from core_analysis.services import mutual_fund_flows as flows
        fa = flows.fund_activity("F1", 12)
        self.assertTrue(fa["ok"])
        # Latest transition p2->p3: X exited, Y held.
        self.assertEqual(fa["summary"]["exited"], 1)
        self.assertEqual(fa["summary"]["held"], 1)

    def test_fund_activity_classifies_fund_schemes_not_equity(self):
        """Closed-end schemes read as "Mutual Fund", whether the register
        mislabels them (RSY2/SAEF2 under Commercial Banks) or does not carry
        them at all (PRVU MFS by name only)."""
        from core_analysis.models import CompanyProfile, MutualFundHolding
        # Register: a fund mislabelled under an equity sector, and a real bank.
        CompanyProfile.objects.create(symbol="SAEF2", sector_name="Commercial Banks",
                                      security_name="Sanima Equity Fund-2")
        CompanyProfile.objects.create(symbol="NABIL", sector_name="Commercial Banks",
                                      security_name="Nabil Bank Limited")

        def hold(pf, script, kitta, name):
            MutualFundHolding.objects.create(portfolio=pf, script=script,
                                             kitta=Decimal(kitta), company_name=name)
        for period in (self.p2, self.p3):
            pf = self._pf("F3", period)
            hold(pf, "SAEF2", 500, "Sanima Equity Fund-2")            # register fix
            hold(pf, "PRVU MFS", 500, "Prabhu Systematic Investment Scheme")  # name only
            hold(pf, "NABIL", 500, "Nabil Bank Limited")             # stays a bank

        from core_analysis.services import mutual_fund_flows as flows
        fa = flows.fund_activity("F3", 12)
        sec = {r["script"]: r["sector"] for r in fa["rows"]}
        self.assertEqual(sec["SAEF2"], "Mutual Fund")
        self.assertEqual(sec["PRVU MFS"], "Mutual Fund")
        self.assertEqual(sec["NABIL"], "Commercial Banks")
        self.assertNotIn("Uncategorised", fa["sectors"])


class NepseDataExportTests(SimpleTestCase):
    """The generic NEPSE Data export streams every row of the on-screen report
    as CSV or Excel, reusing the same ``build()`` as the page."""

    _BUILT = {
        "rows": [
            {"symbol": "ABC", "name": "Alpha, Beta & Co", "close": 123.4},
            {"symbol": "XYZ", "name": "Zed", "close": 9.0},
        ],
        "meta": {},
        "columns": [
            {"key": "symbol", "label": "Symbol", "type": "str"},
            {"key": "name", "label": "Company", "type": "str"},
            {"key": "close", "label": "Close", "type": "num"},
        ],
        "title": "Today's Price",
    }

    def setUp(self):
        self.rf = RequestFactory()

    def _export(self, params, built=None):
        from core_analysis import nepse_data_views as v
        with patch.object(v.nr, "build", return_value=built or self._BUILT) as b:
            req = self.rf.get("/nepse-data/export/todays-price/", params)
            return v.nepse_data_export(req, "todays-price"), b

    def test_csv_streams_header_and_rows_and_forces_all(self):
        resp, build = self._export({"format": "csv"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp["Content-Type"])
        self.assertIn("attachment; filename=", resp["Content-Disposition"])
        self.assertTrue(resp["Content-Disposition"].endswith('.csv"'))
        body = b"".join(resp.streaming_content).decode("utf-8-sig")
        lines = body.splitlines()
        self.assertEqual(lines[0], "Symbol,Company,Close")
        # A comma inside a value is quoted, not split into a new column.
        self.assertIn('"Alpha, Beta & Co"', body)
        self.assertEqual(len(lines), 3)  # header + two rows
        # Export is unpaged regardless of what the page requested.
        self.assertEqual(build.call_args.args[1].get("page_size"), "all")

    def test_xlsx_is_a_valid_workbook(self):
        import io
        from openpyxl import load_workbook
        resp, _ = self._export({"format": "xlsx"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("spreadsheetml", resp["Content-Type"])
        self.assertTrue(resp["Content-Disposition"].endswith('.xlsx"'))
        ws = load_workbook(io.BytesIO(resp.content)).active
        self.assertEqual(ws.max_row, 3)
        self.assertEqual([ws.cell(1, c).value for c in (1, 2, 3)],
                         ["Symbol", "Company", "Close"])

    def test_unknown_format_falls_back_to_csv(self):
        resp, _ = self._export({"format": "pdf"})
        self.assertIn("text/csv", resp["Content-Type"])

    def test_blocked_window_returns_400_with_reason(self):
        blocked = dict(self._BUILT, rows=[],
                       meta={"blocked": True, "warning": "Too many rows."})
        resp, _ = self._export({"format": "csv"}, built=blocked)
        self.assertEqual(resp.status_code, 400)
        self.assertIn(b"Too many rows", resp.content)

    def test_unknown_slug_404s(self):
        from django.http import Http404
        from core_analysis import nepse_data_views as v
        with self.assertRaises(Http404):
            v.nepse_data_export(self.rf.get("/x/"), "no-such-report")


class SeasonalExportTests(SimpleTestCase):
    """Month-to-month seasonal export: both month languages, both metrics,
    numeric cells, and a graceful error when the engine has no data."""

    _PAYLOAD = {
        "ok": True,
        "columns": [
            {"key": "NEPSE INDEX", "label": "NEPSE Index"},
            {"key": "BANKING SUBINDEX", "label": "Banking Subindex"},
        ],
        "matrix_rows": [
            {"month": "July", "month_np": "Shrawan",
             "cells": [{"ret_text": "+5.60%", "opp_text": "+8.38%"},
                       {"ret_text": "-1.00%", "opp_text": "+2.00%"}],
             "row_avg": {"ret_text": "+2.30%", "opp_text": "+5.19%"}},
            {"month": "August", "month_np": "Bhadra",
             "cells": [{"ret_text": "-2.17%", "opp_text": "-0.38%"},
                       {"ret_text": "", "opp_text": ""}],
             "row_avg": {"ret_text": "-1.00%", "opp_text": "+0.50%"}},
        ],
        "total_row": {"label": "Average",
                      "cells": [{"ret_text": "+1.00%", "opp_text": "+4.00%"},
                                {"ret_text": "-1.50%", "opp_text": "+1.00%"}],
                      "grand": {"ret_text": "+0.65%", "opp_text": "+2.08%"}},
    }

    def setUp(self):
        self.rf = RequestFactory()

    _CLOSES = {
        "ok": True,
        "indices": ["NEPSE Index", "Banking Subindex"],
        "rows": [
            {"index": "NEPSE Index", "year": 2025, "month_no": 6, "month": "June",
             "month_np": "Ashadh", "period": "2025-06", "last_date": "2025-06-30",
             "close": 2600.0, "high": 2650.0, "low": 2500.0, "sessions": 20,
             "return_pct": None, "flags": ""},
            {"index": "NEPSE Index", "year": 2025, "month_no": 7, "month": "July",
             "month_np": "Shrawan", "period": "2025-07", "last_date": "2025-07-31",
             "close": 2860.0, "high": 2900.0, "low": 2590.0, "sessions": 22,
             "return_pct": 10.0, "flags": ""},
            {"index": "Banking Subindex", "year": 2025, "month_no": 7, "month": "July",
             "month_np": "Shrawan", "period": "2025-07", "last_date": "2025-07-31",
             "close": 1400.0, "high": 1420.0, "low": 1300.0, "sessions": 3,
             "return_pct": None, "flags": "few sessions"},
        ],
    }

    def _export(self, params, payload=None, closes=None):
        from core_analysis import seasonal_views as v
        with patch.object(v, "build_seasonal_payload", return_value=payload or self._PAYLOAD), \
                patch.object(v, "build_monthly_closes", return_value=closes or self._CLOSES):
            return v.seasonal_export(self.rf.get("/seasonal/export/", params))

    def test_closes_csv_long_format_with_flags(self):
        resp = self._export({"format": "csv", "dataset": "closes"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("seasonal_monthly_closes_", resp["Content-Disposition"])
        lines = b"".join(resp.streaming_content).decode("utf-8-sig").splitlines()
        self.assertTrue(lines[0].startswith("Index,Year,Month No,English Month,Nepali Month"))
        self.assertEqual(len(lines), 4)
        self.assertIn("NEPSE Index,2025,7,July,Shrawan,2025-07,2025-07-31,2860.0", lines[2])
        self.assertTrue(lines[3].endswith(",few sessions"))

    def test_closes_index_filter(self):
        resp = self._export({"format": "csv", "dataset": "closes", "index": "banking subindex"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("seasonal_monthly_closes_banking_subindex_", resp["Content-Disposition"])
        lines = b"".join(resp.streaming_content).decode("utf-8-sig").splitlines()
        self.assertEqual(len(lines), 2)  # header + the single Banking row
        self.assertTrue(lines[1].startswith("Banking Subindex,2025,7,"))

    def test_closes_index_filter_xlsx_matrix_has_only_picked(self):
        import io
        from openpyxl import load_workbook
        resp = self._export({"format": "xlsx", "dataset": "closes", "index": "NEPSE Index"})
        wb = load_workbook(io.BytesIO(resp.content))
        self.assertEqual(wb.sheetnames, ["Monthly Closes", "Close Matrix"])
        self.assertEqual([c.value for c in wb["Close Matrix"][1]],
                         ["Period", "English Month", "Nepali Month", "NEPSE Index"])
        self.assertEqual(wb["Monthly Closes"].max_row, 3)

    def test_closes_unknown_index_is_400(self):
        resp = self._export({"format": "csv", "dataset": "closes", "index": "Nope"})
        self.assertEqual(resp.status_code, 400)

    def test_closes_all_means_no_filter(self):
        resp = self._export({"format": "csv", "dataset": "closes", "index": ""})
        self.assertEqual(len(b"".join(resp.streaming_content).splitlines()), 4)

    def test_matrix_xlsx_carries_closes_sheets(self):
        import io
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(self._export({"format": "xlsx"}).content))
        self.assertEqual(wb.sheetnames, ["Seasonal Return", "Monthly Closes", "Close Matrix"])
        cm = wb["Close Matrix"]
        self.assertEqual([c.value for c in cm[1]],
                         ["Period", "English Month", "Nepali Month", "NEPSE Index", "Banking Subindex"])
        self.assertEqual(cm.max_row, 3)  # header + 2025-06 + 2025-07
        self.assertIsNone(cm.cell(2, 5).value)  # Banking had no June close
        self.assertEqual(cm.cell(3, 4).value, 2860.0)

    def test_csv_has_both_month_languages_and_numeric_cells(self):
        resp = self._export({"format": "csv"})
        self.assertEqual(resp.status_code, 200)
        body = b"".join(resp.streaming_content).decode("utf-8-sig")
        lines = body.splitlines()
        self.assertEqual(
            lines[0],
            "Nepali Month,English Month,"
            "NEPSE Index - Return %,NEPSE Index - Opportunity %,"
            "Banking Subindex - Return %,Banking Subindex - Opportunity %,"
            "All Indices - Return %,All Indices - Opportunity %",
        )
        # Nepali + English both present on the row; % stripped to a number.
        self.assertTrue(lines[1].startswith("Shrawan,July,5.6,8.38,"))
        # A missing cell stays blank, not "nan" / "-".
        self.assertIn("Bhadra,August,-2.17,-0.38,,,", lines[2])
        self.assertTrue(lines[-1].startswith(",Average,"))
        self.assertEqual(len(lines), 4)  # header + 2 months + average

    def test_xlsx_dimensions_and_numeric_type(self):
        import io
        from openpyxl import load_workbook
        resp = self._export({"format": "xlsx"})
        self.assertEqual(resp.status_code, 200)
        ws = load_workbook(io.BytesIO(resp.content)).active
        self.assertEqual(ws.title, "Seasonal Return")
        self.assertEqual((ws.max_row, ws.max_column), (4, 8))
        self.assertEqual(ws.cell(2, 1).value, "Shrawan")
        self.assertEqual(ws.cell(2, 2).value, "July")
        self.assertIsInstance(ws.cell(2, 3).value, float)

    def test_no_data_returns_400(self):
        resp = self._export({"format": "csv"}, payload={"ok": False, "reason": "no data"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn(b"no data", resp.content)


class IndexPickerDedupeTests(TestCase):
    """The Datewise Indices picker lists each index once, not once per session.

    Regression: NepseMarketIndex.Meta.ordering is ("-business_date",
    "sector_name"); a ``values_list("sector_name").distinct()`` that is
    materialised folds those ordering columns into SELECT DISTINCT, so
    business_date made every (name, date) pair distinct and the picker showed
    one "Banking SubIndex" per trading day instead of one in total.
    """

    def _row(self, d, name, api_id):
        from core_analysis.models import NepseMarketIndex
        z = Decimal("0")
        return NepseMarketIndex(
            api_id=api_id, business_date=d, sector_name=name,
            open_index=z, high_index=z, low_index=z, close_index=z,
            absolute_change=z, percentage_change=z, turnover_values=z,
            turnover_volume=0, total_transaction=0,
            number_52_weeks_high=z, number_52_weeks_low=z,
            created_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
        )

    def test_names_are_deduped_across_sessions(self):
        from django.core.cache import cache
        from core_analysis.models import NepseMarketIndex
        from core_analysis.services import nepse_reports as nr
        d1, d2 = date(2026, 9, 29), date(2026, 9, 30)
        NepseMarketIndex.objects.bulk_create([
            self._row(d1, "NEPSE Index", 1), self._row(d2, "NEPSE Index", 2),
            self._row(d1, "Banking SubIndex", 3), self._row(d2, "Banking SubIndex", 4),
        ])
        cache.delete("ndr:indexnames")
        try:
            # Two sessions, two indices -> two names, not four.
            self.assertEqual(nr.index_names(), ["Banking SubIndex", "NEPSE Index"])
        finally:
            cache.delete("ndr:indexnames")


class InventoryDataStatusTests(TestCase):
    """The freshness strip at the top of the Raw Inventory Manager."""

    def _fake_max(self, dates):
        def _max(model, field="business_date", **flt):
            return dates.get(model.__name__)
        return _max

    def test_feeds_are_graded_against_the_newest_price_day(self):
        from core_analysis.services import data_status as ds
        price = date(2026, 11, 1)
        dates = {
            "NepseDailyStockPrice": price,
            "NepseMarketIndex": price,                      # ok
            "NepseFloorsheet": price - timedelta(days=1),   # warn
            "NepseMarketCapDaily": price - timedelta(days=9),  # stale
            "StockPriceAdjustment": None,                   # none
            "MarketDepthSnapshot": price,
            "MutualFundNav": price,
            "FundaFundamentalSnapshot": "2026/27 Q1",
        }
        with patch.object(ds, "_max", self._fake_max(dates)):
            out = ds.build(today=date(2026, 11, 2))
        by = {r["label"]: r for r in out["rows"]}
        self.assertEqual(by["Prices"]["state"], "ok")
        self.assertEqual(by["Indices"]["state"], "ok")
        self.assertEqual(by["Floorsheet"]["state"], "warn")
        self.assertEqual(by["Floorsheet"]["note"], "1 day behind")
        self.assertEqual(by["Market cap"]["state"], "stale")
        self.assertEqual(by["Adjusted prices"]["state"], "none")
        self.assertEqual(by["Fundamentals"]["note"], "2026/27 Q1 — 0/0 companies")
        self.assertEqual(by["Fund NAV"]["state"], "ok")       # weekly feed, 1 day old
        self.assertEqual(out["worst"], "stale")

    def test_prices_older_than_the_holiday_window_are_stale(self):
        from core_analysis.services import data_status as ds
        dates = {"NepseDailyStockPrice": date(2026, 7, 10)}
        with patch.object(ds, "_max", self._fake_max(dates)):
            out = ds.build(today=date(2026, 11, 2))
        self.assertEqual(out["rows"][0]["state"], "stale")
        self.assertIn("days behind", out["rows"][0]["note"])


class InventoryTabRearrangeTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user(
            username="inv-admin", password="StrongPass123!", is_staff=True)
        self.client.force_login(self.staff)
        # The insurer dropdown reads the unmanaged FinancialStatement table,
        # which the test DB does not have.
        p = patch("core_analysis.services.life_indicators.tickers_by_sector", return_value={})
        p.start(); self.addCleanup(p.stop)

    def test_manual_stock_row_create_is_refused(self):
        from core_analysis.models import CompanyProfile, StockPriceAdjustment
        response = self.client.post(reverse("crud_operations"), {
            "action": "create", "company": "TYPO", "business_date": "2026-11-01",
            "external_id": "1", "security_id": "1", "close_price_adj": "100",
        })
        self.assertRedirects(response, reverse("crud_dashboard"), fetch_redirect_response=False)
        self.assertFalse(CompanyProfile.objects.filter(symbol="TYPO").exists())
        self.assertEqual(StockPriceAdjustment.objects.count(), 0)

    def test_inventory_tab_renders_status_strip_and_grouped_cards(self):
        response = self.client.get(reverse("crud_dashboard"), {"active_tab": "inventory"})
        html = response.content.decode()
        self.assertIn('id="invStatusHead"', html)
        self.assertIn('id="invFromDate"', html)
        self.assertIn(reverse("trigger_market_cap_sync"), html)
        self.assertIn(reverse("trigger_market_depth_sync"), html)
        self.assertNotIn("Add New Stock Record", html)
        # Rare things open collapsed.
        self.assertIn('<details class="inv-details" id="lifeIndicators">', html)
        self.assertIn('id="invRecentRows"', html)

    def test_market_cap_button_reports_feed_failure(self):
        from django.core.management.base import CommandError
        with patch("core_analysis.views.call_command", side_effect=CommandError("feed down")):
            response = self.client.post(reverse("trigger_market_cap_sync"), follow=True)
        msgs = [str(m) for m in response.context["messages"]]
        self.assertTrue(any("Market cap sync failed" in m for m in msgs), msgs)

    def test_market_depth_button_caps_the_range(self):
        with patch("core_analysis.views.call_command") as cc:
            response = self.client.post(reverse("trigger_market_depth_sync"),
                                        {"from_date": "2026-01-01", "to_date": "2026-03-01"}, follow=True)
        cc.assert_not_called()
        msgs = [str(m) for m in response.context["messages"]]
        self.assertTrue(any("limited to 31 days" in m for m in msgs), msgs)

    def test_sync_buttons_are_staff_only(self):
        self.client.logout()
        for name in ("trigger_market_cap_sync", "trigger_market_depth_sync"):
            response = self.client.post(reverse(name))
            self.assertEqual(response.status_code, 302)
            self.assertIn("login", response["Location"])


class SectorGradingScoringTests(SimpleTestCase):
    """Port of the Excel grading workbooks: rank scores, grades, bands, signals."""

    def test_rank_scores_match_excel_rank_avg(self):
        from core_analysis.services.sector_grading import _rank_scores
        # Higher better: smallest -> 0, largest -> 100, tie shares the average rank.
        self.assertEqual(_rank_scores([1, 2, 2, 4], "Higher"), [0.0, 50.0, 50.0, 100.0])
        # Lower better reverses it; a missing value scores a neutral 50.
        self.assertEqual(_rank_scores([1, None, 3], "Lower"), [100.0, 50.0, 0.0])
        # Fewer than two values cannot be ranked -> all neutral.
        self.assertEqual(_rank_scores([5, None], "Higher"), [50.0, 50.0])

    def test_grade_bands_and_signals(self):
        from core_analysis.services.sector_grading import _grade, _signal
        self.assertEqual([_grade(x) for x in (1.9, 2.0, 2.4, 3.0, 3.2, 3.9, 4.6)],
                         ["A+", "A+", "A", "B", "C", "D", "E"])
        self.assertEqual(_signal(2.0, 2.0), "Quality + Fair price")
        self.assertEqual(_signal(2.0, 4.0), "Quality but expensive")
        self.assertEqual(_signal(2.8, 2.0), "Value pick")
        self.assertEqual(_signal(3.5, 2.0), "Cheap but weak")
        self.assertEqual(_signal(2.9, 3.5), "Average, pricey")
        self.assertEqual(_signal(3.6, 3.6), "Weak - avoid")

    def test_score_companies_best_first_with_size_bands(self):
        from core_analysis.services import sector_grading as sg
        cfg = {"F": (("eps", 1),), "V": (("pe", 1),)}
        comps = [
            {"ticker": "AAA", "metrics": {"eps": 30, "pe": 10, "market_cap": 300}},
            {"ticker": "BBB", "metrics": {"eps": 20, "pe": 20, "market_cap": 200}},
            {"ticker": "CCC", "metrics": {"eps": 10, "pe": 30, "market_cap": 100}},
        ]
        out = sg.score_companies(comps, cfg)
        self.assertEqual([c["ticker"] for c in out], ["AAA", "BBB", "CCC"])
        self.assertEqual((out[0]["f_grade"], out[0]["v_grade"], out[0]["final"]), (1.0, 1.0, 1.0))
        self.assertEqual(out[0]["grade"], "A+")
        self.assertEqual(out[2]["final"], 5.0)
        self.assertEqual(out[2]["grade"], "E")
        self.assertEqual([c["size"] for c in out], ["Large", "Mid", "Small"])
        self.assertEqual([c["rank"] for c in out], [1, 2, 3])


class SectorGradingInputsTests(SimpleTestCase):
    """Statement line items -> workbook Data-sheet metrics."""

    def test_bank_layout_matches_workbook_formulas(self):
        from core_analysis.services.sector_grading import company_inputs
        items = {  # EBL 2026/27 Q1 (Rs '000)
            "cb_bs_310_paid_up_capital": 14407445.0,
            "cb_bs_320_reserves_and_surpluses": 20604006.0,
            "cb_bs_320_3_reserves": 16494683.0,
            "cb_is_450_profit_loss_for_the_period": 1252719.0,
            "cb_is_470_distributable_profit": 721537.0,
        }
        m, inp = company_inputs(items, {}, 1, 712.0, 15.0, 0.0049, "bfi")
        self.assertAlmostEqual(m["eps"], 34.7798, places=3)
        self.assertAlmostEqual(inp["bv"], 243.0096, places=3)
        self.assertAlmostEqual(m["pe"], 712 / m["eps"])
        self.assertAlmostEqual(m["reserve_paidup"], 20604006 / 14407445)
        self.assertAlmostEqual(m["div_yield"], 15 / 712 * 100)
        self.assertEqual(m["distributable"], 721537.0)
        self.assertEqual(m["npl"], 0.0049)

    def test_no_total_equity_line_sums_components_and_sentinels(self):
        from core_analysis.services.sector_grading import SENTINEL, company_inputs
        items = {  # Non-life layout without a total-equity line, loss-making
            "nli_bs_210_share_capital": 1000.0,
            "nli_bs_220_special_reserves": 300.0,
            "nli_bs_221_catastrophe_reserves": 50.0,
            "nli_bs_230_retained_earnings": -100.0,
            "nli_bs_240_other_equity": 20.0,
            "nli_bs_360_total_equity_and_liabilities": 99999.0,
            "nli_is_401_2_net_earned_premiums": 400.0,
            "nli_is_421_net_benefits_and_claims_paid": 100.0,
            "nli_is_452_net_profit": -10.0,
        }
        prior = {"nli_is_401_2_net_earned_premiums": 320.0}
        m, inp = company_inputs(items, prior, 2, 500.0, None, None, "general")
        self.assertEqual(inp["equity"], 1270.0)       # never the equity+liabilities total
        self.assertAlmostEqual(m["reserve_paidup"], 0.27)
        self.assertEqual(m["net_profit"], -20.0)      # annualised: -10 x 4 / 2
        self.assertEqual(m["pe"], SENTINEL)           # EPS <= 0 -> ranked worst
        self.assertAlmostEqual(m["claims_ratio"], 0.25)
        self.assertAlmostEqual(m["premium_growth"], 0.25)
        self.assertEqual(m["dps"], 0.0)
        self.assertIsNone(m["debt_equity"])           # no borrowings line -> neutral

    def test_missing_core_inputs_are_reported(self):
        from core_analysis.services.sector_grading import company_inputs
        m, why = company_inputs({"hp_is_490_net_profit": 5.0}, {}, 1, 100.0, None, None, "general")
        self.assertIsNone(m)
        self.assertIn("paid-up", why)


class MarketDepthDailySyncTests(TestCase):
    """The daily close sync loads market depth with --days N."""

    def test_days_window_and_unreachable_feed(self):
        from datetime import date
        from django.core.management import call_command
        from django.core.management.base import CommandError
        import requests
        from core_analysis.management.commands import sync_market_depth as cmd

        seen = []
        with patch.object(cmd.Command, "_sync_day", autospec=True,
                          side_effect=lambda self, s, base, day, *a: seen.append(day) or 0), \
             patch.object(cmd.timezone, "localdate", return_value=date(2026, 12, 23)):
            call_command("sync_market_depth", days=3)
        self.assertEqual(seen, [date(2026, 12, 21), date(2026, 12, 22), date(2026, 12, 23)])

        with patch.object(requests.Session, "get", side_effect=requests.ConnectionError("down")) as g:
            with self.assertRaises(CommandError):
                call_command("sync_market_depth", days=3)
        self.assertEqual(g.call_count, 1)                 # stops at the first failed connection


class BacktestWarmupTests(SimpleTestCase):
    """The older backtests are warmed on earlier history and trade only from the From date."""

    @staticmethod
    def _frame(n=700):
        import numpy as np
        import pandas as pd
        t = np.arange(n)
        close = 500 + 60 * np.sin(t / 45.0) + 0.08 * t
        days = pd.bdate_range("2023-01-02", periods=n)
        return pd.DataFrame({"business_date": days, "open_price_adj": close, "high_price_adj": close + 3,
                             "low_price_adj": close - 3, "close_price_adj": close, "volume": 1000 + (t % 7) * 400})

    def test_no_entry_before_trade_from_and_result_ignores_extra_history(self):
        import pandas as pd
        from core_analysis.services.moving_average import run_ema_50_200_long_only_simulation as ema
        from core_analysis.services.RSI_SMA import run_rsi_sma_long_only_simulation as rsi
        from core_analysis.services.strategy_tester import run_t3ma_macd_ribbon_simulation as t3
        from core_analysis.services.CCI import run_cci_long_only_simulation as cci
        df = self._frame()
        start = df["business_date"].iloc[450]
        for run in (ema, rsi, t3, cci):
            m, trades = run(df.copy(), trade_from=start.date().isoformat())
            self.assertNotIn("error", m, run.__name__)
            if not trades.empty:
                self.assertTrue((pd.to_datetime(trades["entry_date"]) >= start).all(), run.__name__)
            # 100 fewer warm-up bars must not move a single trade
            m2, trades2 = run(df.iloc[100:].copy(), trade_from=start.date().isoformat())
            self.assertEqual(len(trades), len(trades2), run.__name__)
        m, trades = ema(df.copy(), trade_from=start.date().isoformat())
        self.assertTrue(all(trades["entry_signal"] == "EMA 50 > EMA 200") if not trades.empty else True)
        _, everything = ema(df.copy())
        self.assertGreaterEqual(len(everything), len(trades))


class ChartEpochTests(SimpleTestCase):
    def test_epoch_ms_is_milliseconds_at_any_datetime_resolution(self):
        import pandas as pd
        from core_analysis.views import _epoch_ms
        want = [1766620800000, 1766707200000]                 # 2025-12-25, 2025-12-26 UTC
        days = pd.Series(pd.to_datetime(["2025-12-25", "2025-12-26"]))
        for unit in ("s", "ms", "us", "ns"):
            self.assertEqual(list(_epoch_ms(days.astype(f"datetime64[{unit}]"))), want, unit)
        self.assertEqual(list(_epoch_ms(pd.Series(["2025-12-25", "2025-12-26"]))), want)


class ShareBasisTests(TestCase):
    """Per-share figures use the ordinary shares listed today, not paid-up / 100."""

    BANK = {"cb_bs_310_paid_up_capital": 32058000.0,            # incl. Rs 5 bn preference
            "cb_bs_320_reserves_and_surpluses": 30000000.0,
            "cb_is_450_profit_loss_for_the_period": 2433000.0}

    def test_preference_capital_is_out_of_eps_and_book_value(self):
        from core_analysis.services.sector_grading import company_inputs
        gross, _ = company_inputs(self.BANK, {}, 1, 555.0, 10.0, None, "bfi")
        m, inp = company_inputs(self.BANK, {}, 1, 555.0, 10.0, None, "bfi",
                                shares=270580.0, pref_capital=5000000.0)
        self.assertAlmostEqual(gross["eps"], 2433000 * 4 / 320580, places=3)
        self.assertAlmostEqual(m["eps"], 2433000 * 4 / 270580, places=3)
        self.assertAlmostEqual(inp["bv"], (32058000 + 30000000 - 5000000) / 270580, places=3)
        self.assertLess(m["pe"], gross["pe"])

    def test_face_value_and_later_bonus(self):
        from core_analysis.services.sector_grading import company_inputs
        items = {"hp_bs_310_paid_up_capital": 1000000.0, "hp_bs_320_reserves": 500000.0,
                 "hp_is_490_net_profit": 50000.0}
        hundred, _ = company_inputs(items, {}, 4, 200.0, 10.0, None, "general")
        ten, inp = company_inputs(items, {}, 4, 200.0, 10.0, None, "general", face=10.0)
        self.assertAlmostEqual(hundred["eps"], 5.0)
        self.assertAlmostEqual(ten["eps"], 0.5)                       # ten times the shares
        self.assertAlmostEqual(ten["div_yield"], 10 * 10 / 200.0)    # 10% of a Rs 10 share
        bonus, _ = company_inputs(items, {}, 4, 200.0, 10.0, None, "general", shares=12000.0)
        self.assertAlmostEqual(bonus["eps"], 50000 / 12000)

    def test_right_shares_bring_money_and_a_bonus_does_not(self):
        from core_analysis.services import sector_grading as sg
        since = sg.quarter_end("2026/27", 1)
        self.assertEqual(since, date(2026, 10, 17))
        right = [(date(2026, 11, 27), 0.0, 325.0, 250.0)]            # NICA: one for two at Rs 100
        self.assertEqual(sg.shares_now(1000.0, 1500.0, 100.0, right, since), (1500.0, 500.0))
        self.assertEqual(sg.shares_now(1000.0, 1000.0, 100.0, right, since), (1000.0, 0.0))      # not listed: leave it (CFCL)
        self.assertEqual(sg.shares_now(1000.0, 1500.0, 100.0, right, date(2027, 1, 14)), (1500.0, 0.0))    # a later report has the money
        bonus = [(date(2026, 12, 28), 4.75, 384.0, 366.59)]
        self.assertEqual(sg.shares_now(1000.0, 1047.5, 100.0, bonus, since)[1], 0.0)
        self.assertAlmostEqual(sg.shares_now(1000.0, 24.0, 100.0, bonus, since)[0], 1047.5)      # NGPL's listed figure is unusable
        self.assertEqual(sg.shares_now(1100.0, 1000.0, 100.0, [], since), (1100.0, 0.0))         # filed but not listed yet
        items = {"hp_bs_310_paid_up_capital": 100000.0, "hp_bs_320_reserves": 20000.0, "hp_is_490_net_profit": 6000.0}
        old, _ = sg.company_inputs(items, {}, 4, 200.0, None, None, "general", shares=1500.0)
        new, _ = sg.company_inputs(items, {}, 4, 200.0, None, None, "general", shares=1500.0, raised=50000.0)
        self.assertAlmostEqual(old["bvps"], 80.0)
        self.assertAlmostEqual(new["bvps"], 170000 / 1500)
        self.assertEqual((new["eps"], new["roe"]), (old["eps"], old["roe"]))

    def test_share_basis_reads_the_price_adjustment(self):
        from core_analysis.models import ListedShares, PriceAdjustmentEvent
        from core_analysis.services import sector_grading as sg
        ListedShares.objects.create(symbol="RTX", listed_shares=1_500_000)
        PriceAdjustmentEvent.objects.create(symbol="RTX", ex_date=date(2026, 11, 27), factor=0.77, prior_close=325, adjusted_prior_close=250,
                                            reason="Rights / other")
        data = {"RTX": {("2026/27", 1): {"hp_bs_100_paid_up_capital": 100000.0}}}
        with patch("core_analysis.services.morningstar._par_value", return_value=100.0), patch("core_analysis.models.FinancialStatement.objects") as fs:
            fs.filter.return_value.values_list.return_value = []         # not in the test database
            shares, pref, face, note, raised = sg._share_basis("Hydro Power", {"RTX": ("2026/27", 1)}, data)["RTX"]
        self.assertEqual((shares, pref, face, raised), (1500.0, 0.0, 100.0, 50000.0))
        self.assertIn("50% right shares at Rs 100", note)

    def test_morningstar_restates_only_when_more_shares_are_listed(self):
        from types import SimpleNamespace
        from core_analysis.models import ListedShares
        from core_analysis.services import morningstar as ms

        def tk(filed):
            return SimpleNamespace(extra={}, cur={}, c=lambda fs, key: filed if key == "outstanding_shares" else None)

        ListedShares.objects.create(symbol="UPX", listed_shares=1_500_000)
        ListedShares.objects.create(symbol="SAMEX", listed_shares=1_010_000)
        ListedShares.objects.create(symbol="LOWX", listed_shares=800_000)
        ts = {"UPX": tk(1000.0), "SAMEX": tk(1000.0), "LOWX": tk(1000.0)}
        with patch.object(ms, "_par_value", return_value=100.0):
            ms._attach_share_scale(ts)
        self.assertAlmostEqual(ts["UPX"].extra["share_scale"], 1 / 1.5)
        self.assertIn("50% more shares", ts["UPX"].extra["share_note"])
        self.assertNotIn("share_scale", ts["SAMEX"].extra)             # inside the 3% tolerance
        self.assertNotIn("share_scale", ts["LOWX"].extra)              # never scaled up
        from core_analysis.models import PriceAdjustmentEvent
        PriceAdjustmentEvent.objects.create(symbol="UPX", ex_date=date(2026, 11, 27), factor=0.77, prior_close=325, adjusted_prior_close=250,
                                            reason="Rights / other")
        with patch.object(ms, "_par_value", return_value=100.0):
            ms._attach_share_scale(ts, date(2026, 10, 17))
        self.assertAlmostEqual(ts["UPX"].extra["right_money"], 500 * 100 / 1500)      # Rs 100 on each of the 500 new shares


class ChecklistPrivateNumberTests(TestCase):
    PAYLOAD = {"ok": True, "as_of": "2026-12-23", "checks": [], "rows": []}

    @override_settings(CHECKLIST_WHATSAPP="9800000000")
    def test_default_number_goes_to_staff_only(self):
        from django.contrib.auth import get_user_model
        with patch("core_analysis.services.daily_checklist.build_checklist", return_value=dict(self.PAYLOAD)):
            self.assertNotIn("whatsapp", self.client.get("/fundamentals/checklist/").json())
            u = get_user_model().objects.create_user("plain", password="x")
            self.client.force_login(u)
            self.assertNotIn("whatsapp", self.client.get("/fundamentals/checklist/").json())
            u.is_staff = True
            u.save()
            self.assertEqual(self.client.get("/fundamentals/checklist/").json()["whatsapp"], "9800000000")


class SectorGradingApiTests(SimpleTestCase):
    _PAYLOAD = {
        "ok": True, "sector": "Commercial Banks", "kind": "bfi", "periods": ["2026/27 Q1"],
        "weights": [{"key": "eps", "label": "EPS", "group": "F", "weight": 20, "better": "Higher", "fmt": "num"}],
        "rows": [{"rank": 1, "ticker": "EBL", "name": "Everest Bank", "size": "Large", "period": "2026/27 Q1",
                  "f_grade": 1.29, "v_grade": 3.93, "final": 2.08, "grade": "A", "signal": "Quality but expensive",
                  "price": 712.0, "metrics": {"eps": 34.78}, "scores": {"eps": 94.4}}],
        "excluded": [],
    }

    def _get(self, params, payload=None):
        from core_analysis import grading_views as v
        with patch.object(v.sg, "available_sectors", return_value=["Commercial Banks", "Finance"]),                 patch.object(v.sg, "build_sector_grading", return_value=payload or self._PAYLOAD):
            return v.sector_grading_api(RequestFactory().get("/fundamentals/grading/", params))

    def test_json_defaults_to_commercial_banks(self):
        resp = self._get({"sector": "Nope"})
        d = json.loads(resp.content)
        self.assertEqual(d["sector"], "Commercial Banks")
        self.assertEqual(d["sectors"], ["Commercial Banks", "Finance"])

    def test_csv_download(self):
        resp = self._get({"sector": "Commercial Banks", "format": "csv"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("grading_commercial_banks_", resp["Content-Disposition"])
        lines = resp.content.decode("utf-8-sig").splitlines()
        self.assertTrue(lines[0].startswith("Rank,Ticker,Company,Size,Period"))
        self.assertTrue(lines[1].startswith("1,EBL,Everest Bank,Large,2026/27 Q1"))
        self.assertTrue(lines[1].endswith(",34.78,94.4"))

    def test_csv_error_is_400(self):
        resp = self._get({"format": "csv"}, payload={"ok": False, "error": "No data"})
        self.assertEqual(resp.status_code, 400)


class SeasonalForwardOutlookTests(SimpleTestCase):
    """Next-3-months card: regime split, month in progress, warning text."""

    def _series(self, end_up):
        # ~4 years of weekday sessions; the last stretch either rallies
        # (ends above its 200-day average) or slides (ends below it).
        days = pd.bdate_range("2022-11-01", "2026-11-20")
        n = len(days)
        base = 1000 + 50 * np.sin(np.arange(n) / 40.0)
        tail = np.linspace(0, 200 if end_up else -200, 120)
        base[-120:] = base[-120] + tail
        return pd.DataFrame({"date": days, "close": base, "high": base + 3, "low": base - 3})

    def test_needs_enough_history(self):
        from core_analysis.services.seasonal_returns import forward_outlook
        short = self._series(True).tail(200)
        self.assertIsNone(forward_outlook(short))

    def test_three_months_with_in_progress_first(self):
        from core_analysis.services.seasonal_returns import forward_outlook
        out = forward_outlook(self._series(False))
        self.assertTrue(out["below"])
        self.assertEqual([r["month"] for r in out["rows"]], ["November", "December", "January"])
        self.assertTrue(out["rows"][0]["in_progress"])
        self.assertFalse(out["rows"][1]["in_progress"])
        self.assertIn("mtd_str", out["rows"][0])
        self.assertNotIn("mtd_str", out["rows"][1])
        # Regime split never loses years: matched + other <= all.
        r = out["rows"][1]
        self.assertLessEqual(r.get("match_n", 0) + r.get("other_n", 0), r["all_n"])
        self.assertIn("below its 200-day average", out["warning"])

    def test_above_regime_message(self):
        from core_analysis.services.seasonal_returns import forward_outlook
        out = forward_outlook(self._series(True))
        self.assertFalse(out["below"])
        self.assertEqual(out["rows"][1]["regime"], "Above 200-day")
        self.assertIn("above its 200-day average", out["warning"])


if __name__ == "__main__":
    unittest.main()


# ── Hydropower desk (DoED royalty register) ────────────────────────────────

_DOED_PLANT_HTML = """<table><tr><th>S.N</th><th>License No.</th><th>Name</th><th>Address</th><th>River</th>
<th>Capacity (KW)</th><th>Issue Date</th><th>COD</th><th>Validity</th><th></th></tr>
<tr><td>1</td><td>6</td><td><a href="/rmsdoed/Core/Home/PlantCreate/1">Chilime Plant </a>
<br /> &nbsp;<label class="label label-info"> <a href="/rmsdoed/Core/Home/CompanyCreate/1"> Chilime Hydropower Company Ltd. </a></label> </td>
<td> <small>  Shyafrubesi  <br /> Province 1</small> </td><td>Chilime</td>
<td align="center"> &nbsp; <span class="label label-warning">  22100 </span> </td><td>2054/04/26</td>
<td>2060/05/07<br />&nbsp;<span class="label label-info">  23 years, 3 months, 3 days</span></td><td>2104/11/30</td><td></td></tr>
</table>"""

_DOED_ENERGY_HTML = """<select name="FiscalId"><option value="0">Choose Fiscal Year</option>
<option value="20">083/84</option><option value="19">082/83</option></select>
<table><tr><td></td><td>Previous Due</td><td>0.00</td><td></td></tr>
<tr><th>S.N</th><th>Year Month</th><th>Metered Energy</th><th>Additional Energy</th><th>Internal Consumption</th>
<th>Transmission Loss</th><th>Total Energy Generation</th><th>Backfeed Energy From NEA</th><th>Backfeed Amount</th>
<th>Seasional Rate</th><th>Billed Amount to NEA</th><th>Amount paid by NEA Rs.</th><th>Late COD &amp; Other Fine Rs.</th>
<th>Short Supply</th><th>Royalty Chargeable Rs.</th><th>Royalty Amount.</th><th>Remarks</th><th></th></tr>
<tr><td>1</td><td>2082/3</td><td>12052240.00</td><td></td><td></td><td></td><td>12052240.00</td><td>11280.00</td>
<td>121,824.00</td><td>8.17</td><td></td><td>98,344,976.80</td><td></td><td></td><td>98,466,800.80</td><td>9,846,680.08</td><td></td><td></td></tr>
<tr><td>2</td><td>2082/12</td><td>8761000.00</td><td>1466770.00</td><td></td><td></td><td>10227770.00</td><td>200.00</td>
<td>2,160.00</td><td>8.17</td><td></td><td>77,559,631.60</td><td></td><td></td><td>77,561,791.60</td><td>7,756,179.16</td><td>excess</td><td></td></tr>
<tr><td>Energy Royalty</td><td>114,818,966.79</td><td></td></tr></table>"""


class DoedParserTests(SimpleTestCase):
    def test_plant_list_splits_plant_and_company(self):
        from core_analysis.services import doed_hydro as h
        p = h.parse_plant_list(_DOED_PLANT_HTML)
        self.assertEqual(len(p), 1)
        p = p[0]
        self.assertEqual((p["doed_id"], p["company_doed_id"]), (1, 1))
        self.assertEqual(p["name"], "Chilime Plant")
        self.assertEqual(p["company_name"], "Chilime Hydropower Company Ltd.")
        self.assertEqual(p["capacity_kw"], 22100.0)
        self.assertEqual((p["cod_bs"], p["validity_bs"]), ("2060/05/07", "2104/11/30"))

    def test_fiscal_years_sorted(self):
        from core_analysis.services import doed_hydro as h
        self.assertEqual(h.parse_fiscal_years(_DOED_ENERGY_HTML), [(19, "082/83"), (20, "083/84")])

    def test_energy_rows_shift_label_one_month_forward(self):
        # DoED labels FY 082/83 as 2082/3 .. 2083/2; the energy month is label + 1.
        from core_analysis.services import doed_hydro as h
        rows = h.parse_energy(_DOED_ENERGY_HTML)
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[0]["bs_year"], rows[0]["bs_month"], rows[0]["doed_label"]), (2082, 4, "2082/3"))
        self.assertEqual((rows[1]["bs_year"], rows[1]["bs_month"]), (2083, 1))   # 2082/12 -> Baisakh 2083
        self.assertEqual(rows[0]["total_kwh"], 12052240.0)
        self.assertEqual(rows[0]["revenue"], 98344976.80)
        self.assertAlmostEqual(rows[0]["royalty"] / rows[0]["royalty_chargeable"], 0.10, places=4)
        self.assertEqual(rows[1]["additional_kwh"], 1466770.0)

    def test_year_end_adjustment_row_is_month_13_not_baishakh(self):
        # DoED's 13th row of a fiscal year ("2081/13") is a year-end adjustment. It used to be
        # shifted onto Baishakh and overwrite that real month (same plant/year/month key).
        from core_analysis.services import doed_hydro as h
        self.assertEqual(h.label_to_month("2081/13"), (2081, h.ADJUSTMENT_MONTH))
        self.assertEqual(h.label_to_month("2081/12"), (2082, 1))          # real Baishakh 2082
        self.assertEqual(h.fy_end_year("080/81"), 2081)                   # sync() keys the adjustment here
        self.assertNotEqual((h.fy_end_year("080/81"), h.ADJUSTMENT_MONTH), h.label_to_month("2081/12"))
        self.assertFalse(h.month_finished(2081, h.ADJUSTMENT_MONTH))       # never counted as a month


class DoedMatchTests(SimpleTestCase):
    PROFILES = [("CHCL", "Chilime Hydropower Company Limited"), ("NYADI", "Nyadi Hydropower Limited"),
                ("DORDI", "Dordi Khola Jal Bidyut Company Limited"), ("DHEL", "Daramkhola Hydro Energy Limited"),
                ("PPL", "People's Power Limited"), ("PHCL", "Peoples Hydropower Company Limited"),
                ("AHPC", "Arun Valley Hydropower Development Co. Ltd."), ("BHPL", "Barahi Hydropower Public Limited"),
                ("RIDIPO", "Ridi Power Company Limited Promoter")]

    def _m(self, names):
        from core_analysis.services import doed_hydro as h
        return h.match_symbols(names, self.PROFILES)

    def test_spelling_variants_match(self):
        m = self._m(["Chilime Hydropower Company Ltd.", "Dordi Khola Jalvidyut Co. Limited",
                     "Daram Khola Hydro Energy Limited", "Peoples Power Limited", "Arun Valley HP Dev. Ltd",
                     "Barahi Hydropower Ltd"])
        self.assertEqual(m, {"Chilime Hydropower Company Ltd.": "CHCL", "Dordi Khola Jalvidyut Co. Limited": "DORDI",
                             "Daram Khola Hydro Energy Limited": "DHEL", "Peoples Power Limited": "PPL",
                             "Arun Valley HP Dev. Ltd": "AHPC", "Barahi Hydropower Ltd": "BHPL"})

    def test_look_alikes_and_unlisted_stay_unmatched(self):
        m = self._m(["Myagdi Hydropower Limited", "Nepal Electricity Authority", "Ridi Power Company Ltd"])
        self.assertEqual(m, {})   # never Nyadi; promoter-share listings are ignored


class DoedMetricsTests(SimpleTestCase):
    def _months(self, start_y, start_m, n, kwh, rev_per_kwh=5.0, roy=0.02):
        out, y, m = [], start_y, start_m
        for _ in range(n):
            rev = kwh * rev_per_kwh
            out.append({"bs_year": y, "bs_month": m, "total_kwh": kwh, "revenue": rev,
                        "royalty_chargeable": rev, "royalty": rev * roy})
            m += 1
            if m > 12:
                y, m = y + 1, 1
        return out

    def test_trailing_window_plf_yoy_and_royalty(self):
        from core_analysis.services import doed_hydro as h
        months = self._months(2081, 4, 12, 1_000_000) + self._months(2082, 4, 12, 1_100_000)
        r = h.plant_metrics(2000, months, cod_bs="2070/01/01", validity_bs="2110/01/01", today=date(2026, 11, 27))
        self.assertEqual(r["latest"], "2083/03")
        self.assertEqual(r["n12"], 12)
        self.assertAlmostEqual(r["gen12_gwh"], 13.2)
        self.assertAlmostEqual(r["plf"], round(13_200_000 / (2000 * 8760) * 100, 1))
        self.assertEqual(r["yoy"], 10.0)
        self.assertEqual(r["royalty_rate"], 2.0)
        self.assertEqual(r["tariff"], 5.0)
        self.assertAlmostEqual(r["dry_share"], 33.3, places=1)   # 4 of 12 equal months
        self.assertTrue(12 < r["years_op"] < 14)
        self.assertTrue(1 < r["step_up_in"] < 3)
        self.assertTrue(25 < r["license_left"] < 28)   # BS 2110 ~ AD 2053

    def test_short_history_has_no_plf_or_yoy(self):
        from core_analysis.services import doed_hydro as h
        r = h.plant_metrics(2000, self._months(2083, 1, 5, 900_000))
        self.assertEqual(r["n12"], 5)
        self.assertIsNone(r["plf"])
        self.assertIsNone(r["yoy"])

    def test_bs_to_ad_is_close(self):
        from core_analysis.services import doed_hydro as h
        # 1 Baisakh 2083 = 14 Apr 2026; 1 Shrawan 2083 ~ 17 Jul 2026
        self.assertLessEqual(abs((h.bs_to_ad(2083, 1, 1) - date(2026, 4, 14)).days), 3)
        self.assertLessEqual(abs((h.bs_to_ad(2083, 4, 1) - date(2026, 7, 17)).days), 5)


class HydroDeskViewTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        from core_analysis.models import CompanyProfile, HydroEnergyMonth, HydroPlant
        cache.clear()
        CompanyProfile.objects.create(symbol="CHCL", security_name="Chilime Hydropower Company Limited",
                                      sector_name="Hydro Power")
        p = HydroPlant.objects.create(doed_id=1, name="Chilime Plant", company_name="Chilime Hydropower Company Ltd.",
                                      symbol="CHCL", capacity_kw=22100, cod_bs="2060/05/07", validity_bs="2104/11/30")
        HydroPlant.objects.create(doed_id=99, name="Kaligandaki A HP", company_name="Nepal Electricity Authority",
                                  capacity_kw=144000)
        for i in range(12):
            y, m = (2082, 4 + i) if i < 9 else (2083, i - 8)
            HydroEnergyMonth.objects.create(plant=p, fiscal_year="082/83", bs_year=y, bs_month=m,
                                            total_kwh=12e6, revenue=98e6, royalty_chargeable=98e6, royalty=9.8e6)
        self.c = Client(HTTP_HOST="127.0.0.1")

    def test_old_url_redirects_to_fundamentals_tab(self):
        r = self.c.get(reverse("hydro_desk"))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r["Location"], reverse("fundamental_analysis") + "?tab=hydro")

    def test_fundamentals_page_has_hydro_tab(self):
        # industry.sectors() reads an external table absent from the test DB.
        with patch("core_analysis.services.industry.sectors", return_value=["Hydro Power"]):
            r = self.c.get(reverse("fundamental_analysis"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'data-tab="hydro"')
        self.assertContains(r, 'id="panel-hydro"')
        self.assertContains(r, "core_analysis/js/hydro-desk")   # hashed name under the manifest
        self.assertNotContains(r, "</span>Hydropower</a>")   # no separate nav link any more

    def test_api_rolls_plants_up_to_company(self):
        with patch("core_analysis.services.sector_grading.build_sector_grading", return_value={"ok": False}):
            d = self.c.get(reverse("hydro_api")).json()
        self.assertTrue(d["ok"])
        self.assertEqual(d["kpis"]["plants"], 2)
        self.assertEqual(d["kpis"]["listed"], 1)
        c = d["companies"][0]
        self.assertEqual((c["symbol"], c["plants"], c["mw"]), ("CHCL", 1, 22.1))
        self.assertEqual(c["gen12_gwh"], 144.0)
        self.assertEqual(c["royalty_rate"], 10.0)
        self.assertEqual(c["latest"], "2083/03")
        self.assertIn("Nepal Electricity Authority", d["unmatched"])

    def test_csv_and_series(self):
        with patch("core_analysis.services.sector_grading.build_sector_grading", return_value={"ok": False}):
            r = self.c.get(reverse("hydro_api"), {"format": "csv"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("CHCL", r.content.decode())
        s = self.c.get(reverse("hydro_series_api"), {"symbol": "chcl"}).json()
        self.assertEqual(len(s["rows"]), 12)
        self.assertTrue(any(row["dry"] for row in s["rows"]))
        self.assertEqual(self.c.get(reverse("hydro_series_api"), {"symbol": "bad sym!"}).status_code, 400)

    def test_no_data_is_503(self):
        from core_analysis.models import HydroPlant
        from django.core.cache import cache
        HydroPlant.objects.all().delete()
        cache.clear()
        self.assertEqual(self.c.get(reverse("hydro_api")).status_code, 503)


class DoedDataQuirkTests(TestCase):
    def test_sales_prefers_royalty_chargeable(self):
        # Solu: "amount paid" column broken (~Rs 0.05/kWh), chargeable base is right.
        from core_analysis.services import doed_hydro as h
        self.assertEqual(h.sales({"revenue": 381556.78, "royalty_chargeable": 85116992.87}), 85116992.87)
        self.assertEqual(h.sales({"revenue": 98e6, "royalty_chargeable": None}), 98e6)

    def test_unfinished_month_is_ignored(self):
        from core_analysis.services import doed_hydro as h
        today = date(2026, 11, 27)                     # ~11 Mangsir 2083
        self.assertTrue(h.month_finished(2083, 7, today))    # Kartik ended
        self.assertFalse(h.month_finished(2083, 8, today))   # Mangsir in progress
        months = [{"bs_year": 2083, "bs_month": 7, "total_kwh": 5e6, "revenue": 1, "royalty_chargeable": 1, "royalty": 0},
                  {"bs_year": 2083, "bs_month": 8, "total_kwh": 0.0, "revenue": None, "royalty_chargeable": None, "royalty": None}]
        self.assertEqual(h.plant_metrics(1000, months, today=today)["latest"], "2083/07")

    def test_trailing_month_with_missing_plants_is_partial(self):
        from django.core.cache import cache
        from core_analysis.models import HydroEnergyMonth, HydroPlant
        from core_analysis.services import doed_hydro as h
        cache.clear()
        a = HydroPlant.objects.create(doed_id=1, name="A", symbol="API", capacity_kw=10000)
        b = HydroPlant.objects.create(doed_id=2, name="B", symbol="API", capacity_kw=10000)
        for m in (1, 2, 3):
            HydroEnergyMonth.objects.create(plant=a, fiscal_year="082/83", bs_year=2083, bs_month=m, total_kwh=5e6)
            if m < 3:
                HydroEnergyMonth.objects.create(plant=b, fiscal_year="082/83", bs_year=2083, bs_month=m, total_kwh=5e6)
        rows = h.monthly_series(symbol="API")["rows"]
        self.assertEqual([r["partial"] for r in rows], ["", "", "1 of 2 plants reported"])
        self.assertIsNone(rows[-1]["cf"])


class DoedLocationTests(SimpleTestCase):
    def test_parse_coords_dms_range_decimal_and_placeholder(self):
        from core_analysis.services import doed_hydro as h
        # Hidi Khola: two DMS points (intake / powerhouse) -> midpoint
        lat, lon = h.parse_coords("28o 22' 22\"\t28o 23' 04\"", "84o 29' 12\"\t84o 31' 05\"")
        self.assertAlmostEqual(lat, 28.3786, places=3)
        self.assertAlmostEqual(lon, 84.5024, places=3)
        self.assertEqual(h.parse_coords("28.3728", "84.5012"), (28.3728, 84.5012))
        self.assertIsNone(h.parse_coords("39.7817", "-89.6501"))   # DoED placeholder (Illinois)
        self.assertIsNone(h.parse_coords("", ""))

    def test_district_lookup(self):
        from core_analysis.services import doed_hydro as h
        self.assertEqual(h.district_at(27.72, 85.32), "Kathmandu")
        self.assertEqual(h.district_at(39.78, -89.65), "")
        self.assertEqual(h.match_district("Chitwan"), "Chitawan")
        self.assertEqual(h.district_from_text("Sabhapokhari-1, (Dhupu) Shankhuwasabha"), "Sankhuwasabha")
        self.assertEqual(h.district_from_text("Chisapani, Ilam Province 1"), "Ilam")

    def test_locate_trusts_coordinates_over_office_district(self):
        # Rahughat Mangale: DMS points in Myagdi, district dropdown says Lalitpur.
        from core_analysis.services import doed_hydro as h
        loc = h.locate(194, {"district_raw": "Lalitpur", "lat_raw": "28o 28' 30\"\t28o 31' 50\"",
                             "lon_raw": "83o 30' 00\"\t83o 31' 32\"", "municipality": "Llitpur"})
        self.assertEqual((loc["loc_source"], loc["district"]), ("doed", "Myagdi"))

    def test_locate_falls_back_to_district_then_manual(self):
        from core_analysis.services import doed_hydro as h
        loc = h.locate(115, {"district_raw": "Dolakha", "lat_raw": "", "lon_raw": ""})
        self.assertEqual((loc["loc_source"], loc["district"], loc["province"]), ("district", "Dolakha", "Bagmati"))
        self.assertLess(abs(loc["lat"] - 27.79), 0.2)
        chilime = h.locate(1, {"district_raw": "", "lat_raw": "39.7817", "lon_raw": "-89.6501",
                               "municipality": "Shyafrubesi"}, address="Shyafrubesi Province 1")
        self.assertEqual((chilime["loc_source"], chilime["district"]), ("district", "Rasuwa"))

    def test_naxa_match_needs_name_and_capacity(self):
        from core_analysis.services import doed_hydro as h
        lat, lon = h.naxa_point("Midim Khola(Karapu) HPP", 3000)     # bracketed alias ignored
        self.assertAlmostEqual(lat, 28.1907, places=3)
        self.assertAlmostEqual(lon, 84.285, places=3)
        self.assertIsNone(h.naxa_point("Midim Khola(Karapu) HPP", 30000))   # capacity off
        self.assertIsNone(h.naxa_point("No Such Plant", 3000))

    def test_locate_priority_doed_then_naxa_then_district(self):
        from core_analysis.services import doed_hydro as h
        blank = {"district_raw": "Lamjung", "lat_raw": "", "lon_raw": ""}
        # No DoED coordinates: the naxa point wins over the district centre.
        loc = h.locate(75, blank, name="Midim Khola(Karapu) HPP", capacity_kw=3000)
        self.assertEqual((loc["loc_source"], loc["district"]), ("naxa", "Lamjung"))
        self.assertAlmostEqual(loc["lat"], 28.1907, places=3)
        # Valid DoED coordinates still beat naxa.
        loc = h.locate(75, {"district_raw": "Lamjung", "lat_raw": "28.30", "lon_raw": "84.40"},
                       name="Midim Khola(Karapu) HPP", capacity_kw=3000)
        self.assertEqual(loc["loc_source"], "doed")
        # No name match: district centre as before.
        loc = h.locate(75, blank, name="No Such Plant", capacity_kw=3000)
        self.assertEqual(loc["loc_source"], "district")


class HydroGradingBasisTests(SimpleTestCase):
    """Hydro departs from the workbook: trailing-12m profit, ROE floor, net worth."""

    # UPPER (Rs '000): paid-up 21.18 bn, equity ~11.08 bn (book value ~52),
    # 2026/27 Q1 YTD +1,656 M; 2025/26 Q1 YTD +1,675 M, full year +926 M.
    ITEMS = {"hp_bs_100_paid_up_capital": 21180000.0, "hp_bs_190_total_equity": 11077140.0,
             "hp_is_300_net_profit_loss": 1656000.0}
    PRIOR_Q1 = {"hp_is_300_net_profit_loss": 1675000.0}
    PRIOR_Q4 = {"hp_is_300_net_profit_loss": 926000.0}

    def test_ttm_replaces_wet_season_q1_times_four(self):
        from core_analysis.services.sector_grading import company_inputs
        old, _ = company_inputs(self.ITEMS, self.PRIOR_Q1, 1, 193.0, 0.0, None, "general")
        new, inp = company_inputs(self.ITEMS, self.PRIOR_Q1, 1, 193.0, 0.0, None, "general",
                                  prior_annual=self.PRIOR_Q4, ttm=True, roe_on_par=True)
        self.assertAlmostEqual(old["eps"], 1656000 * 4 / 211800, places=3)      # ~31.3
        self.assertAlmostEqual(new["net_profit"], 1656000 + 926000 - 1675000)   # 907 M
        self.assertAlmostEqual(new["eps"], 907000 / 211800, places=3)           # ~4.3
        self.assertEqual(inp["earnings_basis"], "trailing 12m")
        self.assertAlmostEqual(new["bvps"], 11077140 / 211800, places=3)        # ~52.3

    def test_roe_floor_at_par_stops_loss_shrunk_equity_inflating_roe(self):
        from core_analysis.services.sector_grading import company_inputs
        plain, _ = company_inputs(self.ITEMS, self.PRIOR_Q1, 1, 193.0, 0.0, None, "general",
                                  prior_annual=self.PRIOR_Q4, ttm=True)
        floored, _ = company_inputs(self.ITEMS, self.PRIOR_Q1, 1, 193.0, 0.0, None, "general",
                                    prior_annual=self.PRIOR_Q4, ttm=True, roe_on_par=True)
        self.assertAlmostEqual(plain["roe"], plain["eps"] / plain["bvps"])     # divides by 52
        self.assertAlmostEqual(floored["roe"], floored["eps"] / 100.0)         # divides by par

    def test_ttm_falls_back_without_prior_year_and_uses_q4_as_is(self):
        from core_analysis.services.sector_grading import company_inputs
        m, inp = company_inputs(self.ITEMS, {}, 1, 193.0, 0.0, None, "general", ttm=True)
        self.assertAlmostEqual(m["net_profit"], 1656000 * 4)
        self.assertEqual(inp["earnings_basis"], "annualised (no prior-year data)")
        m4, inp4 = company_inputs(self.ITEMS, {}, 4, 193.0, 0.0, None, "general", ttm=True)
        self.assertAlmostEqual(m4["net_profit"], 1656000)
        self.assertEqual(inp4["earnings_basis"], "full year")

    def test_hydro_config_scores_net_worth_and_more_debt_weight(self):
        from core_analysis.services.sector_grading import SECTOR_CONFIG
        f = dict(SECTOR_CONFIG["Hydro Power"]["F"])
        self.assertEqual((f["bvps"], f["debt_equity"]), (15, 15))
        self.assertTrue(SECTOR_CONFIG["Hydro Power"]["ttm"])
        self.assertNotIn("ttm", SECTOR_CONFIG["Commercial Banks"])   # other sectors keep the workbook method


_DOED_ROYALTY_HTML = """<table><tr><th>S.N</th><th>Plant Name</th><th>Previous Balance</th><th>Receivable</th>
<th>Received</th><th>Due</th><th></th></tr>
<tr><td>1</td><td> <small>Lower Solu Hydropower Project </small> <label class="label label-info">82,000 kW</label> </td>
<td><small>0.00</small></td><td><small>47,604,871.41</small></td><td><small>0.00</small></td>
<td><small>47,604,871.41</small></td>
<td><a class="btn-link" href="/rmsdoed/Core/Home/EnergyDetailIndex?FiscalId=19&amp;PlantId=195">View Details</a></td></tr>
<tr><td colspan="4">Total</td><td><b>4,323,006,947.17</b></td><td><b>-828,078,919.97</b></td></tr></table>"""


class DoedRoyaltyTests(TestCase):
    def test_parse_plantwise_uses_plant_id_link(self):
        from core_analysis.services import doed_hydro as h
        rows = h.parse_royalty_plantwise(_DOED_ROYALTY_HTML)
        self.assertEqual(rows, [{"doed_id": 195, "prev_balance": 0.0, "receivable": 47604871.41,
                                 "received": 0.0, "due": 47604871.41}])

    def test_arrears_rule(self):
        from core_analysis.services import doed_hydro as h
        unpaid = h.royalty_arrears({"082/83": {"receivable": 47.6e6, "received": 0.0, "due": 47.6e6}}, "082/83")
        self.assertEqual((unpaid["paid_pct"], unpaid["due_m"], unpaid["arrears"]), (0.0, 47.6, True))
        cleared = h.royalty_arrears({"082/83": {"receivable": 10e6, "received": 12e6, "due": -2e6}}, "082/83")
        self.assertEqual((cleared["paid_pct"], cleared["due_m"], cleared["arrears"]), (120.0, 0.0, False))
        small = h.royalty_arrears({"082/83": {"receivable": 0.6e6, "received": 0.0, "due": 0.6e6}}, "082/83")
        self.assertFalse(small["arrears"])                      # under Rs 1 M is not flagged
        self.assertIsNone(h.royalty_arrears({}, "082/83"))

    def test_desk_flags_company_on_completed_year_only(self):
        from django.core.cache import cache
        from core_analysis.models import HydroPlant, HydroRoyaltyYear
        from core_analysis.services import doed_hydro as h
        cache.clear()
        p = HydroPlant.objects.create(doed_id=195, name="Lower Solu", symbol="SOHL", capacity_kw=82000)
        HydroRoyaltyYear.objects.create(plant=p, fiscal_year="082/83", receivable=47.6e6, received=0, due=47.6e6)
        HydroRoyaltyYear.objects.create(plant=p, fiscal_year="083/84", receivable=1e6, received=0, due=1e6)
        with patch("core_analysis.services.sector_grading.build_sector_grading", return_value={"ok": False}):
            d = h.build_hydro_desk(force=True)
        c = d["companies"][0]
        self.assertEqual(d["kpis"]["royalty_fy"], "082/83")    # 083/84 is still running
        self.assertTrue(c["royalty_arrears"])
        self.assertEqual(c["flag"], "Royalty arrears Rs 47.6M (FY 082/83)")
        self.assertEqual(d["kpis"]["arrears"], 1)


_LOCKIN_HTML = """<table class="table" id="lockInTable"><thead class="table-light"><tr>
<th>Symbol</th><th>Listed In NEPSE</th><th>LTP</th><th>Share Outstanding</th><th>Shares Floated</th>
<th>Promoter Shares</th><th>Promoter Lock-In Till</th><th>Locked Share</th><th>MF &amp; Others Lock-In Till</th>
</tr></thead><tbody>
<tr><td>APHL</td><td>2026-06-08 (2083-02-25)</td><td class="text-end">577.00</td><td>4,700,000</td><td>921,294</td>
<td>3,290,000</td><td>2029-04-23 (2086-01-10)</td><td>3,778,706</td><td>2026-10-23 (2083-07-07)</td></tr>
<tr><td>NABIL</td><td>1984-11-08</td><td>557.00</td><td>270,569,316</td><td>-</td><td>-</td><td>-</td><td>-1</td><td>-</td></tr>
<tr><td>MKCL</td><td>2023-12-04 (2080-08-18)</td><td>900.00</td><td>7,560,000</td><td>1,466,640</td>
<td>6,093,360</td><td>2026-12-04 (2083-08-19)</td><td>6,093,360</td><td>-</td></tr>
</tbody></table>"""


class LockInTests(TestCase):
    def test_parse_dates_numbers_and_unknowns(self):
        from datetime import date
        from core_analysis.services import lockins
        rows = {r["symbol"]: r for r in lockins.parse_lockins(_LOCKIN_HTML)}
        a = rows["APHL"]
        self.assertEqual((a["listed_date"], a["listed_date_bs"]), (date(2026, 6, 8), "2083-02-25"))
        self.assertEqual((a["promoter_lockin_till"], a["promoter_lockin_till_bs"]), (date(2029, 4, 23), "2086-01-10"))
        self.assertEqual((a["ltp"], a["shares_outstanding"], a["locked_shares"]), (577.0, 4700000, 3778706))
        n = rows["NABIL"]                                   # old AD-only date, "-" and "-1"
        self.assertEqual((n["listed_date"], n["listed_date_bs"]), (date(1984, 11, 8), ""))
        self.assertIsNone(n["promoter_lockin_till"])
        self.assertIsNone(n["locked_shares"])
        self.assertIsNone(n["shares_floated"])

    def test_layout_change_is_an_error_not_silent(self):
        from core_analysis.services import lockins
        with self.assertRaises(ValueError):
            lockins.parse_lockins("<html><p>maintenance</p></html>")
        with self.assertRaises(ValueError):
            lockins.parse_lockins(_LOCKIN_HTML.replace("Locked Share", "Locked Qty"))

    def test_sync_and_upcoming_window(self):
        from datetime import date
        from core_analysis.models import PromoterLockIn
        from core_analysis.services import lockins
        res = lockins.sync(page=_LOCKIN_HTML, log=lambda *_: None)
        self.assertEqual(res, {"rows": 3, "new": 3})
        self.assertEqual(lockins.sync(page=_LOCKIN_HTML, log=lambda *_: None)["new"], 0)   # re-run = update
        self.assertEqual(PromoterLockIn.objects.count(), 3)
        up = lockins.upcoming(days=90, today=date(2026, 11, 30))
        self.assertEqual([(r["symbol"], r["days_left"], r["locked_pct"]) for r in up], [("MKCL", 4, 80.6)])
        self.assertTrue(lockins.lockin_expiring("mkcl", today=date(2026, 11, 30)))
        self.assertFalse(lockins.lockin_expiring("APHL", today=date(2026, 11, 30)))    # ends 2029
        self.assertFalse(lockins.lockin_expiring("NABIL", today=date(2026, 11, 30)))   # no lock-in
        mf = lockins.upcoming(days=90, today=date(2026, 10, 1), kind="mf")
        self.assertEqual([r["symbol"] for r in mf], ["APHL"])


_COMPANIES_HTML = """<table id="companiesTable" class="table"><thead><tr><th>NEPSE Code</th><th>Script / Ticker</th>
<th>Company Name</th><th>Sector</th><th>Trading?</th><th>Status</th><th>Listing Date</th><th>Actions</th></tr></thead>
<tbody>
<tr><td>131</td><td>NABIL</td><td>Nabil Bank Limited</td><td>Commercial Banks</td>
<td> <span class="badge bg-success">Yes</span> </td><td><span class="badge">Active</span></td><td>1985-11-24</td><td></td></tr>
<tr><td>9206</td><td>RSML</td><td>Reliance Spinning Mills</td><td>Manufacturing And Processing</td>
<td><span>Yes</span></td><td>Active</td><td>2026-02-13</td><td></td></tr>
<tr><td>216</td><td>ACEDBL</td><td>Ace Development Bank Ltd.</td><td>Development Banks</td>
<td><span>No</span></td><td>Delisted</td><td>1996-11-20</td><td></td></tr>
<tr><td>0001_no_listed</td><td>SANFLF</td><td>Some New Fund</td><td>Mutual Fund</td>
<td><span>No</span></td><td>Active</td><td>2026-11-01</td><td></td></tr>
</tbody></table>"""


class CompanyDetailsTests(TestCase):
    def test_parse(self):
        from datetime import date
        from core_analysis.services import company_details as cd
        rows = {r["symbol"]: r for r in cd.parse_companies(_COMPANIES_HTML)}
        self.assertEqual((rows["NABIL"]["nepse_code"], rows["NABIL"]["is_trading"], rows["NABIL"]["listing_date"]),
                         (131, True, date(1985, 11, 24)))
        self.assertFalse(rows["ACEDBL"]["is_trading"])
        self.assertIsNone(rows["SANFLF"]["nepse_code"])          # placeholder code
        with self.assertRaises(ValueError):
            cd.parse_companies(_COMPANIES_HTML.replace("Trading?", "Tradable"))

    def test_sync_fills_details_keeps_names_and_prefers_feed_id(self):
        from core_analysis.models import CompanyProfile
        from core_analysis.services import company_details as cd
        CompanyProfile.objects.create(symbol="NABIL", security_name="Our Nabil name", sector_name="Commercial Banks")
        CompanyProfile.objects.create(symbol="RSML", security_name="RSML", sector_name="Manufacturing And Processing")
        CompanyProfile.objects.create(symbol="AceDBL", security_name="Ace", sector_name="Development Banks",
                                      status="Delisted")                       # mixed-case legacy key
        with patch.object(cd, "_feed_security_ids", return_value={"RSML": 9306}):   # official feed id
            res = cd.sync(page=_COMPANIES_HTML, log=lambda *_: None)
        self.assertEqual((res["updated"], res["created"]), (3, 1))
        self.assertEqual(res["mismatches"], ["RSML page 9206 -> feed 9306"])
        n = CompanyProfile.objects.get(symbol="NABIL")
        self.assertEqual((n.nepse_code, n.is_trading, n.security_name), (131, True, "Our Nabil name"))
        self.assertEqual(CompanyProfile.objects.get(symbol="RSML").nepse_code, 9306)
        self.assertEqual(CompanyProfile.objects.get(symbol="AceDBL").nepse_code, 216)
        new = CompanyProfile.objects.get(symbol="SANFLF")
        self.assertEqual((new.security_name, new.nepse_code, new.is_trading), ("Some New Fund", None, False))
        self.assertEqual(CompanyProfile.objects.filter(symbol__iexact="ACEDBL").count(), 1)   # no duplicate row


class DailyChecklistTests(SimpleTestCase):
    def test_bonus_ex_date_is_not_a_crash(self):
        from datetime import date
        from core_analysis.services.daily_checklist import adjusted_closes
        # 10% bonus on day 3: price 550 -> 500, NEPSE adjusts previous_close to 500
        obs = [(date(2026, 11, 1), 540, 530), (date(2026, 11, 2), 550, 540), (date(2026, 11, 3), 505, 500)]
        adj = adjusted_closes(obs)
        self.assertEqual(adj[-1], 505.0)
        self.assertAlmostEqual(adj[1], 500.0, places=2)          # 550 / 1.1
        self.assertAlmostEqual(adj[0], 540 * 500 / 550, places=2)
        self.assertGreater(adj[-1], adj[1])                      # +1% day, not -8%

    def test_smart_money_and_concentration(self):
        from core_analysis.services.daily_checklist import concentration, smart_money_pct
        buy = {1: (500, 0), 2: (200, 0), 3: (100, 0), 4: (200, 0)}      # 1000 shares
        sell = {5: (100, 0), 6: (100, 0), 7: (100, 0), 8: (700, 0)}
        self.assertAlmostEqual(smart_money_pct(buy, sell), 0.0)              # top-3 900 vs 900
        buy2 = {1: (600, 0), 2: (200, 0), 3: (100, 0), 4: (100, 0)}
        self.assertAlmostEqual(smart_money_pct(buy2, sell), 100 * (900 - 900) / 1000)
        sell2 = {b: (100, 0) for b in range(5, 15)}                             # spread selling
        self.assertAlmostEqual(smart_money_pct(buy2, sell2), 100 * (900 - 300) / 1000)
        self.assertIsNone(smart_money_pct({}, {}))
        hhi, risk = concentration({1: (1000, 0)}, {2: (1000, 0)})
        self.assertEqual((round(hhi), risk), (10000, "high"))
        hhi, risk = concentration({b: (10, 0) for b in range(20)}, {})
        self.assertEqual((round(hhi), risk), (500, "low"))

    def test_verdict_rules(self):
        from core_analysis.services.daily_checklist import verdict
        allp = {k: True for k in ("trend", "momentum", "smart", "liquidity", "clean", "valuation", "lockin")}
        self.assertEqual(verdict(allp), "Selected")                                   # 7/7 only
        self.assertEqual(verdict({**allp, "trend": False}), "Watch")                  # 6/7, liquid
        self.assertEqual(verdict({**allp, "liquidity": False}), "")                   # 6/7 but illiquid
        self.assertEqual(verdict({**allp, "trend": False, "smart": False}), "")       # 5/7

    def test_top_picks_ranked_by_strength(self):
        from core_analysis.services.daily_checklist import rank_strength

        def row(sym, verdict, smart, ret5, to, pe, spe=20.0):
            return {"symbol": sym, "verdict": verdict, "smart": smart, "ret5": ret5,
                    "turnover_cr": to, "pe": pe, "sector_pe": spe}
        rows = [row("A", "Selected", 30, 5, 9, 10),      # best on every part
                row("B", "Selected", 20, 3, 5, 15),
                row("C", "Selected", 10, 1, 1, 19),      # worst on every part
                row("W", "Watch", 99, 99, 99, 1)]        # not Selected -> never ranked
        best = rank_strength(rows, best_n=2)
        self.assertEqual([r["symbol"] for r in best], ["A", "B"])
        self.assertEqual([r["best_rank"] for r in best], [1, 2])
        by = {r["symbol"]: r for r in rows}
        self.assertEqual(by["A"]["strength"], 100.0)
        self.assertFalse(by["C"]["best"])
        self.assertIsNone(by["W"]["strength"])
        self.assertNotIn("pe_discount", by["A"])
        self.assertEqual(rank_strength([row("W", "Watch", 1, 1, 1, 1)]), [])

    def test_api_json_and_csv(self):
        payload = {"ok": True, "as_of": "2026-11-27", "checks": [{"key": "trend", "label": "Trend", "rule": "x"}],
                   "rows": [{"verdict": "Selected", "score": 7, "symbol": "NABIL", "name": "Nabil", "sector": "Commercial Banks",
                             "close": 557.0, "chg": -0.4, "sma20": 550.3, "ret5": 1.3, "turnover_cr": 2.9, "smart": 23.1,
                             "hhi": 600, "risk": "low", "pe": 18.2, "sector_pe": 18.3, "lockin_till": None,
                             "checks": {"trend": True}}]}
        with patch("core_analysis.services.daily_checklist.build_checklist", return_value=payload):
            r = self.client.get("/fundamentals/checklist/")
            self.assertEqual(r.json()["rows"][0]["symbol"], "NABIL")
            resp = self.client.get("/fundamentals/checklist/?format=csv")
        self.assertIn("daily_checklist_2026-11-27.csv", resp["Content-Disposition"])
        c = resp.content.decode()
        lines = c.strip().splitlines()
        self.assertIn("Selected,7,NABIL", lines[1])
        self.assertTrue(lines[0].startswith("Top pick,Strength,Verdict"))
        self.assertTrue(lines[1].endswith("pass"))


class ChecklistSopTests(TestCase):
    def test_sop_page_renders(self):
        r = self.client.get("/fundamentals/checklist/sop/")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Daily Checklist SOP")
        self.assertContains(r, "Top 5 picks")


class ChecklistTrackTests(TestCase):
    def _payload(self, session, picks):
        rows = [{"symbol": sym, "verdict": "Selected", "best_rank": rank, "strength": 80.0, "score": 7,
                 "close": 100.0, "sector": "Hydro Power"} for sym, rank in picks]
        rows.append({"symbol": "WWW", "verdict": "Watch", "best_rank": None, "strength": None, "score": 6,
                     "close": 50.0, "sector": "Others"})
        return {"as_of": session, "rows": rows}

    def test_snapshot_upserts_and_backfill_never_overwrites_live(self):
        from core_analysis.models import ChecklistPick
        from core_analysis.services import daily_checklist as dc
        self.assertEqual(dc.save_snapshot(self._payload("2026-11-27", [("AAA", 1), ("BBB", None)])), 2)
        self.assertEqual(set(ChecklistPick.objects.values_list("symbol", flat=True)), {"AAA", "BBB"})  # no Watch
        dc.save_snapshot(self._payload("2026-11-27", [("AAA", 1)]))            # BBB dropped on re-run
        self.assertEqual(list(ChecklistPick.objects.values_list("symbol", flat=True)), ["AAA"])
        self.assertEqual(dc.save_snapshot(self._payload("2026-11-27", [("ZZZ", 1)]), source="backfill"), 0)
        self.assertEqual(list(ChecklistPick.objects.values_list("symbol", flat=True)), ["AAA"])

    def test_forward_returns_vs_index(self):
        from datetime import date, timedelta
        from decimal import Decimal
        from django.utils import timezone
        from core_analysis.models import NepseDailyStockPrice, NepseMarketIndex
        from core_analysis.services import daily_checklist as dc
        start = date(2026, 1, 1)
        for i in range(7):
            d = start + timedelta(days=i)
            c = 100 + 2 * i                                     # stock +2/day
            NepseDailyStockPrice.objects.create(
                api_id=i + 1, business_date=d, security_id="1", symbol="AAA", security_name="A",
                open_price=c, high_price=c, low_price=c, close_price=c, previous_close=c - 2,
                average_traded_price=c, total_traded_quantity=1, total_traded_value=c, total_trades=1,
                market_capitalization=0, fifty_two_week_high=c, fifty_two_week_low=c,
                last_updated_time=timezone.now())
            NepseMarketIndex.objects.create(api_id=i + 1, business_date=d, sector_name="NEPSE INDEX",
                                            open_index=0, high_index=0, low_index=0,
                                            close_index=Decimal(1000 + 10 * i), absolute_change=0,
                                            percentage_change=0, turnover_values=0, turnover_volume=0,
                                            total_transaction=0, number_52_weeks_high=0, number_52_weeks_low=0,
                                            created_at=timezone.now())
        picks = dc.forward_returns([{"session": start, "symbol": "AAA"}], horizons=(5, 10))
        self.assertAlmostEqual(picks[0]["r5"], 10.0)            # 100 -> 110
        self.assertAlmostEqual(picks[0]["x5"], 5.0)             # index 1000 -> 1050 = +5%
        self.assertIsNone(picks[0]["r10"])                      # not reached yet

    def test_market_state_levels(self):
        from datetime import date
        from core_analysis.services import daily_checklist as dc
        up = [(date(2026, 1, 1), 1000.0 + i) for i in range(50)]
        with patch.object(dc, "_index_closes", return_value=up):
            self.assertEqual(dc.market_state(date(2026, 3, 1), 60, with_regime=False)["level"], "healthy")
            self.assertEqual(dc.market_state(date(2026, 3, 1), 30, with_regime=False)["level"], "mixed")
        down = [(date(2026, 1, 1), 1000.0 - i) for i in range(50)]
        with patch.object(dc, "_index_closes", return_value=down):
            m = dc.market_state(date(2026, 3, 1), 20, with_regime=False)
        self.assertEqual((m["level"], m["points"]), ("weak", 0))
        with patch.object(dc, "_index_closes", return_value=down[:10]):
            self.assertEqual(dc.market_state(date(2026, 3, 1), 20, with_regime=False)["level"], "unknown")

    def test_track_api_empty(self):
        from django.core.cache import cache
        cache.clear()
        r = self.client.get("/fundamentals/checklist/track/")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["ok"])


class HydroResearchTests(TestCase):
    HEAD = ("Symbol,Company,Review Priority,Risk / Event Tags,Direct Hydro Capacity (MW),Project Stage,"
            "Contracted Energy (GWh/yr),Energy Basis,MCAP per GWh (NPR m),MCAP per MW (NPR m),"
            "Issuer Rating (latest),Rating Band,Rating Agency,Rating Date,Direct Projects & Status,"
            "Investments / Subsidiaries / Associates,Construction / COD Progress (dated),"
            "Credit & Operational Watchouts,Promoters / Major Shareholders")

    def _csv(self, *rows):
        return ",,,\n,,ANALYST VIEW,,\n" + self.HEAD + "\n" + "\n".join(rows) + "\n"

    def test_parse_and_sync_replaces(self):
        from core_analysis.models import HydroCompanyResearch
        from core_analysis.services import hydro_research as hr
        text = self._csv('upper,Upper Tamakoshi,HIGH,DEBT,456.0,Operating,"2,281.0",PPA,,,D,C / D,ICRA,27-May-26,'
                         '"456 MW, operating","a\nb",x,y,z',
                         "SOHL,Solu,ROUTINE,,82,Operating,444.7,Ref,,,,,,,p,i,c,w,pr")
        rows = hr.parse_sheet(text)
        self.assertEqual([r["symbol"] for r in rows], ["UPPER", "SOHL"])
        self.assertEqual(rows[0]["contracted_gwh"], 2281.0)
        self.assertEqual(rows[0]["rating_date"].isoformat(), "2026-05-27")
        self.assertEqual(rows[0]["investments"], "a\nb")
        self.assertIsNone(rows[1]["mcap_per_mw"])
        hr.sync(text, log=lambda *a: None)
        self.assertEqual(HydroCompanyResearch.objects.count(), 2)
        res = hr.sync(self._csv("SOHL,Solu,HIGH,,82,Operating,,,,,,,,,,,,,"), log=lambda *a: None)
        self.assertEqual((res["rows"], res["removed"]), (1, 1))
        self.assertEqual(HydroCompanyResearch.objects.get().review_priority, "HIGH")

    def test_changed_headings_refused(self):
        from core_analysis.services import hydro_research as hr
        with self.assertRaises(ValueError):
            hr.parse_sheet("Symbol,Name\nAAA,x\n")
        with self.assertRaises(ValueError):
            hr.sync(self._csv(), log=lambda *a: None)       # no rows -> never wipe

    def test_hydro_api_includes_research(self):
        from core_analysis import hydro_views
        from core_analysis.models import HydroCompanyResearch
        HydroCompanyResearch.objects.create(symbol="UPPER", company="Upper", review_priority="HIGH", capacity_mw=456)
        with patch.object(hydro_views.doed_hydro, "build_hydro_desk", return_value={"ok": True, "companies": []}):
            r = self.client.get("/hydro/api/")
        rs = r.json()["research"]
        self.assertEqual((rs[0]["symbol"], rs[0]["review_priority"], rs[0]["capacity_mw"]), ("UPPER", "HIGH", 456))


class DebentureAuctionTests(TestCase):
    def test_cash_flows_follow_poush_ashadh_schedule(self):
        from datetime import date
        from core_analysis.services import debenture_auction as da
        # ADBLD83 as in the workbook: 10.35%, matures 10 Feb 2027, seen on 2 Dec 2026
        flows = da.cash_flows(10.35, date(2027, 2, 10), date(2026, 12, 2))
        self.assertEqual([d for d, _ in flows], [date(2027, 1, 14), date(2027, 2, 10)])
        self.assertAlmostEqual(flows[0][1], 51.75)
        self.assertAlmostEqual(flows[1][1], 1000 + 1000 * 0.1035 * 27 / 365, places=6)   # extra 27 days
        self.assertEqual(da.cash_flows(10.0, date(2026, 8, 22), date(2026, 12, 2)), [])    # matured

    def test_bid_price_and_yield_round_trip(self):
        from datetime import date
        from core_analysis.services import debenture_auction as da
        today = date(2026, 12, 2)
        flows = da.cash_flows(10.5, date(2030, 4, 12), today)
        bid7 = da.present_value(flows, today, 0.07)
        self.assertAlmostEqual(da.irr(flows, today, bid7), 0.07, places=6)
        self.assertGreater(da.present_value(flows, today, 0.06), bid7)                    # lower yield -> higher price
        self.assertIsNone(da.irr([], today, 1000))

    def test_import_workbook_and_api(self):
        import os, tempfile
        from datetime import datetime
        import openpyxl
        from core_analysis.services import debenture_auction as da
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "NEA Debenture list"
        ws.append(["s.n", "Script", "Units", "Coupon", "maturity", "years to maturity", "LTP", "Frequency", "par value"])
        ws.append([1, "AAAD85", 1000, 0.10, datetime(2029, 7, 1), 2.5, 1100, 2, 1000])
        ws.append([2, "BBBD83", 500, 0.09, datetime(2026, 8, 1), -0.3, 1000, 2, 1000])
        w2 = wb.create_sheet("working")
        for r in (["fund a", 20000000], ["fund b", 30000000], ["Total", 50000000], [None],
                  ["Script", "rate"], ["AAAD85", 1050.5], ["buy target ", "around 3 crore"]):
            w2.append(r)
        path = os.path.join(tempfile.mkdtemp(), "auction.xlsx")
        wb.save(path)
        auc, data = da.import_workbook(path, "Test auction")
        self.assertEqual([l["symbol"] for l in data["lots"]], ["AAAD85", "BBBD83"])
        self.assertEqual(data["lots"][0]["coupon_pct"], 10.0)
        self.assertEqual([f["fund"] for f in data["funds"]], ["fund a", "fund b"])
        self.assertEqual((data["bids"], data["buy_target"]), ({"AAAD85": 1050.5}, "around 3 crore"))
        r = self.client.get(f"/fundamentals/auction/?id={auc.id}&rate=6")
        body = r.json()
        self.assertTrue(body["ok"])
        rows = {x["symbol"]: x for x in body["rows"]}
        self.assertEqual(rows["BBBD83"]["status"], "matured")
        self.assertEqual(rows["AAAD85"]["status"], "no price")
        self.assertIsNotNone(rows["AAAD85"]["bid_ytm"])
        self.assertEqual(body["kpis"]["budget"], 50000000)
        self.assertIn("Fair price at 6%", self.client.get(f"/fundamentals/auction/?id={auc.id}&rate=6&format=csv").content.decode())

    def test_book_closure_rule_full_coupon_until_last_buy_day(self):
        from datetime import date
        from core_analysis.services import debenture_auction as da
        cd = date(2027, 1, 14)
        by = da.last_buy_day(cd)
        self.assertEqual(by, date(2027, 1, 4))                     # book close 7 Jan, T+2 -> Mon 4 Jan
        on_time = da.cash_flows(10.0, date(2028, 7, 30), by)
        late = da.cash_flows(10.0, date(2028, 7, 30), date(2027, 1, 5))
        self.assertEqual(on_time[0], (cd, 50.0))                   # full 6-month coupon, Rs 50 per 1,000
        self.assertNotIn(cd, [d for d, _ in late])                 # one day late: goes to the seller
        self.assertFalse(da.next_coupon(10.0, date(2028, 7, 30), date(2027, 1, 5))["eligible"])

    def test_all_listed_source(self):
        from datetime import date
        from core_analysis.models import BondValuation
        from core_analysis.services import debenture_auction as da
        BondValuation.objects.create(symbol="ZZZD90", security_name="Z debenture", coupon_pct=9,
                                     maturity_date=date(2030, 1, 1), issue_size=1_000_000_000)
        d = da.build(source="all", today=date(2026, 12, 2))
        self.assertEqual((d["source"], d["auction"]["id"], d["rows"][0]["units"]), ("all", "all", 1_000_000))
        self.assertEqual(self.client.get("/fundamentals/auction/?id=all").json()["source"], "all")


    def test_valuation_against_interest_rate(self):
        from datetime import date
        from core_analysis.services import debenture_auction as da
        self.assertEqual(da.valuation(7.0, 6.0), "Undervalued")
        self.assertEqual(da.valuation(5.0, 6.0), "Overvalued")
        self.assertEqual(da.valuation(6.1, 6.0), "Fair")
        today = date(2026, 12, 2)
        flows = da.cash_flows(10.0, date(2030, 1, 1), today)
        fair = da.present_value(flows, today, 0.06)
        self.assertAlmostEqual(da.irr(flows, today, fair), 0.06, places=6)   # priced at fair -> yields the rate


class PowerGridTests(TestCase):
    def test_build_classes_voltage_and_filters(self):
        from core_analysis.services import power_grid as pg
        lines = {"features": [
            {"properties": {"power": "line", "voltage": "400000;220000", "name": "Dhalkebar-Inaruwa", "circuits": "2"},
             "geometry": {"type": "LineString", "coordinates": [[86.0, 26.8], [86.5, 26.7]]}},
            {"properties": {"power": "line", "voltage": "220"},                       # tagged in kV
             "geometry": {"type": "LineString", "coordinates": [[87.0, 27.0], [87.1, 27.1]]}},
            {"properties": {"power": "minor_line", "voltage": "11000"},               # dropped
             "geometry": {"type": "LineString", "coordinates": [[85.0, 27.0], [85.1, 27.1]]}},
        ]}
        subs = {"features": [{"properties": {"name": "Dhungesangu 220kv", "voltage": "220000"},
                              "geometry": {"type": "Point", "coordinates": [87.7, 27.3]}}]}
        g = pg.build(lines, subs, "2026-12-02")
        self.assertEqual([f["properties"]["cls"] for f in g["lines"]["features"]], ["400", "220"])
        self.assertEqual(g["substations"]["features"][0]["properties"]["kv"], 220.0)
        self.assertGreater(g["stats"]["km"]["400"], 40)
        with self.assertRaises(ValueError):
            pg.save(pg.build({"features": []}, subs))                              # never wipe the map

    def test_grid_api(self):
        from core_analysis.services import power_grid as pg
        with patch.object(pg, "load", return_value={"lines": {"features": []}, "substations": {"features": []}, "stats": {}}):
            self.assertTrue(self.client.get("/hydro/api/grid/").json()["ok"])
        with patch.object(pg, "load", return_value=None):
            self.assertEqual(self.client.get("/hydro/api/grid/").status_code, 404)


class NeaEnergyTests(TestCase):
    HTML = """<html><body><h3>Energy Details</h3>
      <div class="grid-3x3">
        <div class="d-flex"><span>6,991 MWh</span><span>NEA</span></div>
        <div class="d-flex"><span>30,722 MWh</span><span>IPP</span></div>
        <div class="d-flex"><span>7,761 MWh</span><span>Export</span></div>
        <div class="d-flex invisible"><span>0</span><span>Empty</span></div>
        <div class="d-flex"><span>2,573 MW</span><span>Total Peak Demand</span></div>
      </div><div class="grid-3x3"><div><span>1 MWh</span><span>NEA</span></div></div></body></html>"""

    def test_parse_and_sync(self):
        from datetime import date
        from core_analysis.models import NeaEnergyDay
        from core_analysis.services import nea_energy as ne
        self.assertEqual(ne.parse(self.HTML), {"nea_mwh": 6991.0, "ipp_mwh": 30722.0, "export_mwh": 7761.0, "total_peak_mw": 2573.0})
        ne.sync(self.HTML, today=date(2026, 12, 2))
        ne.sync(self.HTML.replace("30,722", "31,000"), today=date(2026, 12, 2))   # same day -> update
        self.assertEqual(NeaEnergyDay.objects.get().ipp_mwh, 31000.0)
        self.assertEqual(ne.latest(1)[0]["published_on"], "2026-12-02")
        # NEA left the panel unrefreshed: no copy under the next date
        res = ne.sync(self.HTML.replace("30,722", "31,000"), today=date(2026, 12, 3))
        self.assertTrue(res["unchanged"])
        self.assertEqual(NeaEnergyDay.objects.count(), 1)
        # an old stored repeat is skipped when reading
        NeaEnergyDay.objects.create(published_on=date(2026, 12, 4), nea_mwh=6991.0, ipp_mwh=31000.0,
                                    export_mwh=7761.0, total_peak_mw=2573.0)
        self.assertEqual([r["published_on"] for r in ne.latest(2)], ["2026-12-02"])
        with self.assertRaises(ValueError):
            ne.parse("<html><h3>Something else</h3></html>")


class HydroResearchEditTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from core_analysis.models import HydroCompanyResearch
        HydroCompanyResearch.objects.create(symbol="TAMOR", company="Sanima Middle Tamor", capacity_mw=73,
                                            issuer_rating="BB+", watchouts="grid constrained")
        self.user = User.objects.create_user("analyst", password="pw-12345")

    def _post(self, body):
        import json
        return self.client.post("/hydro/api/research/TAMOR/", data=json.dumps(body), content_type="application/json")

    def test_requires_sign_in(self):
        self.assertEqual(self._post({"set": {"issuer_rating": "A"}}).status_code, 403)

    def test_edit_survives_sheet_sync_and_reset(self):
        from core_analysis import hydro_views as hv
        from core_analysis.services import hydro_research as hr
        self.client.force_login(self.user)
        r = self._post({"set": {"issuer_rating": "BBB-", "capacity_mw": "75"}, "my_notes": "Dhungesangu upgrade due 2027"})
        row = r.json()["row"]
        self.assertEqual((row["issuer_rating"], row["capacity_mw"], row["sheet"]["issuer_rating"]), ("BBB-", 75.0, "BB+"))
        self.assertEqual(sorted(row["edited"]), ["capacity_mw", "issuer_rating"])
        # daily sync rewrites the sheet row - our edits stay on top
        text = TestHydroCsv.csv("TAMOR,Sanima Middle Tamor,MEDIUM,GRID,73,Operating,429,PPA,,,BB,BB,CARE,23-Mar-26,p,i,c,w,pr")
        hr.sync(text, log=lambda *a: None)
        row = next(x for x in hv._research_rows() if x["symbol"] == "TAMOR")
        self.assertEqual((row["issuer_rating"], row["sheet"]["issuer_rating"], row["my_notes"]), ("BBB-", "BB", "Dhungesangu upgrade due 2027"))
        row = self._post({"reset": ["issuer_rating"]}).json()["row"]
        self.assertEqual((row["issuer_rating"], row["edited"]), ("BB", ["capacity_mw"]))
        self.assertEqual(self._post({"set": {"capacity_mw": "abc"}}).status_code, 400)
        self.assertEqual(self._post({"set": {"review_priority": "HIGH"}}).status_code, 400)


class TestHydroCsv:
    HEAD = HydroResearchTests.HEAD

    @classmethod
    def csv(cls, *rows):
        return ",,,\n,,ANALYST VIEW,,\n" + cls.HEAD + "\n" + "\n".join(rows) + "\n"


class HydroSeriesNotesTests(TestCase):
    def test_cod_note_and_drop_flag(self):
        from core_analysis.models import HydroEnergyMonth, HydroPlant
        from core_analysis.services import doed_hydro as dh
        p = HydroPlant.objects.create(doed_id=9001, name="Test Khola", symbol="TSTH", capacity_kw=5000, cod_bs="2081/06/04")
        kwh = {(2081, 7): 2.0e6, (2081, 8): 2.0e6, (2082, 7): 2.1e6, (2082, 8): 0.6e6}     # Mangsir 2082 -70%
        for (y, m), v in kwh.items():
            HydroEnergyMonth.objects.create(plant=p, fiscal_year="x", bs_year=y, bs_month=m, total_kwh=v, revenue=v * 5)
        d = dh.monthly_series(symbol="TSTH")
        rows = {r["ym"]: r for r in d["rows"]}
        self.assertIn("COD", rows["2081/07"]["note"])            # no last year: plant not running yet
        self.assertFalse(rows["2082/07"]["drop"])
        self.assertTrue(rows["2082/08"]["drop"])
        self.assertEqual(d["cods"][0]["cod_bs"], "2081/06/04")


class HydroDisruptionTests(TestCase):
    def test_detect_with_revenue_and_keep_cause(self):
        import json
        from django.contrib.auth.models import User
        from core_analysis.models import HydroDisruption, HydroEnergyMonth, HydroPlant
        from core_analysis.services import doed_hydro as dh
        p = HydroPlant.objects.create(doed_id=9101, name="Flood Khola", symbol="FLDH", capacity_kw=10000, cod_bs="2075/01/01")
        for (y, m, kwh) in [(2080, 7, 4e6), (2080, 8, 3e6), (2081, 7, 0.0), (2081, 8, 2.9e6)]:
            HydroEnergyMonth.objects.create(plant=p, fiscal_year="x", bs_year=y, bs_month=m, total_kwh=kwh,
                                            royalty_chargeable=kwh * 6)
        res = dh.detect_disruptions(log=lambda *a: None)
        self.assertEqual(res["records"], 1)                     # Kartik 2081 stopped; Mangsir -3% is fine
        d = HydroDisruption.objects.get()
        self.assertEqual((d.kind, d.bs_month, d.revenue_loss_m), ("stopped", 7, 24.0))   # 4 GWh x Rs 6 = Rs 24 M lost
        u = User.objects.create_user("a", password="pw-12345")
        url = f"/hydro/api/disruption/{d.id}/"
        self.assertEqual(self.client.post(url, json.dumps({"cause": "x"}), content_type="application/json").status_code, 403)
        self.client.force_login(u)
        self.client.post(url, json.dumps({"cause": "Ashoj 2081 flood"}), content_type="application/json")
        dh.detect_disruptions(log=lambda *a: None)              # re-detect keeps the cause
        self.assertEqual(HydroDisruption.objects.get().cause, "Ashoj 2081 flood")
        self.assertEqual(dh.disruption_rows("FLDH")[0]["revenue_loss_m"], 24.0)


class LiveFloorsheetTests(TestCase):
    def _row(self, cid, t, sym="NABIL", rate="500", qty=10):
        return {"id": cid, "contract_id": f"2026120301{cid:06d}", "business_date": "2026-12-03",
                "trade_time": f"2026-12-03T11:{t:02d}:00+05:45", "stock_symbol": sym, "contract_rate": rate,
                "contract_quantity": qty, "contract_amount": str(float(rate) * qty), "buyer_member_id": 58, "seller_member_id": 34}

    def _session(self, pages):
        class Resp:
            def __init__(self, data, code=200):
                self.data, self.status_code, self.headers = data, code, {"content-type": "application/json"}
            def json(self):
                return self.data
            def raise_for_status(self):
                pass
        class S:
            calls = []
            def get(self, url, params=None, **kw):
                S.calls.append(params["pageno"])
                if pages == "closed":
                    return Resp({"detail": "Market live feed is available only between 11:00 AM and 3:00 PM"}, 403)
                return Resp({"count": sum(map(len, pages)), "num_pages": len(pages), "results": pages[params["pageno"] - 1]})
        return S()

    def test_poll_newest_first_stops_at_known(self):
        from core_analysis.models import LiveFloorsheetTrade
        from core_analysis.services import live_floorsheet as lf
        pages = [[self._row(4, 4), self._row(3, 3)], [self._row(2, 2), self._row(1, 1)]]
        self.assertEqual(lf.poll(self._session(pages), log=lambda *a: None)["new"], 4)
        t = LiveFloorsheetTrade.objects.get(contract_id="2026120301000004")
        self.assertEqual((t.symbol, t.quantity, t.buyer, t.seller, float(t.amount)), ("NABIL", 10, 58, 34, 5000.0))
        s = self._session([[self._row(5, 5), self._row(4, 4)], [self._row(3, 3), self._row(2, 2)]])
        self.assertEqual(lf.poll(s, log=lambda *a: None)["new"], 1)          # only #5 is new
        self.assertEqual(s.calls, [1])                                       # page 2 never fetched

    def test_poll_oldest_first_walks_back_from_last_page(self):
        from core_analysis.models import LiveFloorsheetTrade
        from core_analysis.services import live_floorsheet as lf
        lf.poll(self._session([[self._row(1, 1), self._row(2, 2)], [self._row(3, 3)]]), log=lambda *a: None)
        self.assertEqual(LiveFloorsheetTrade.objects.count(), 3)
        s = self._session([[self._row(1, 1), self._row(2, 2)], [self._row(3, 3), self._row(4, 4)]])
        self.assertEqual(lf.poll(s, log=lambda *a: None)["new"], 1)
        self.assertEqual(s.calls, [1, 2])

    def test_closed_feed_and_api(self):
        from datetime import date
        from core_analysis.services import live_floorsheet as lf
        with self.assertRaises(lf.FeedClosed):
            lf.poll(self._session("closed"), log=lambda *a: None)
        lf.poll(self._session([[self._row(2, 2, rate="510"), self._row(1, 1, rate="500")]]), log=lambda *a: None)
        d = self.client.get("/floorsheet/api/live/?date=2026-12-03").json()
        self.assertEqual((d["trades"], d["by_symbol"][0]["ltp"], d["by_symbol"][0]["high"]), (2, 510.0, 510.0))
        self.assertEqual(d["latest"][0]["time"], "11:02:00")
        self.assertIn("Contract,Time (NPT)", self.client.get("/floorsheet/api/live/?date=2026-12-03&format=csv").content.decode())
        self.assertEqual(self.client.get("/floorsheet/api/live/?symbol=bad sym").status_code, 400)


class SopCombinedEngineTests(SimpleTestCase):
    """SOP Combined confluence engine: warm-up window, EMA/MACD level votes,
    blocked-setup counting, the flat-side pure signal and the min_agree note."""

    @staticmethod
    def _frame(closes, start="2024-01-01"):
        import pandas as pd
        dates = pd.bdate_range(start, periods=len(closes))
        return pd.DataFrame({
            "business_date": dates,
            "open_price_adj": closes, "high_price_adj": closes,
            "low_price_adj": closes, "close_price_adj": closes,
            "volume": [1000.0] * len(closes),
        })

    def _rising(self, n=300):
        return self._frame([100 * 1.01 ** i for i in range(n)])

    def test_ema_macd_vote_on_level_not_only_on_a_cross(self):
        from core_analysis.services import sop_strategy as s
        df = self._rising()
        for ind in ("ema", "macd"):
            p = s.INDICATOR_DEFAULTS[ind]
            latched = s._indicator_state(df, ind, p, level=False)
            level = s._indicator_state(df, ind, p)
            # A trend that starts before the indicator is warm never produces
            # a cross, so the old latch stayed flat for the whole series.
            self.assertEqual(int(latched.sum()), 0, ind)
            self.assertTrue(level[-1] == 1 and level.sum() > 150, ind)

    def test_warmup_lets_the_first_window_bar_trade(self):
        from core_analysis.services import sop_strategy as s
        df = self._rising()
        start = df["business_date"].iloc[150]
        m, trades, equity = s.run_sop_combined_simulation(
            df, indicators=["ema", "macd", "donchian"], trade_from=start)
        self.assertNotIn("error", m)
        self.assertEqual(equity["business_date"].iloc[0], start)          # window only
        self.assertEqual(trades["entry_date"].iloc[0], df["business_date"].iloc[151])
        # Same window with no warm-up history: the slow indicators are cold.
        m2, trades2, _ = s.run_sop_combined_simulation(
            df.iloc[150:].reset_index(drop=True), indicators=["ema", "macd", "donchian"])
        self.assertGreater(trades2["entry_date"].iloc[0], trades["entry_date"].iloc[0])

    def test_trade_from_after_the_data_is_an_error(self):
        from core_analysis.services import sop_strategy as s
        m, _, _ = s.run_sop_combined_simulation(self._rising(), trade_from="2099-01-01")
        self.assertIn("error", m)

    def test_a_blocked_setup_counts_once(self):
        import pandas as pd
        from core_analysis.services import sop_strategy as s
        df = self._rising()
        bear = pd.DataFrame({"business_date": df["business_date"], "regime": "Bear"})
        m, trades, _ = s.run_sop_combined_simulation(
            df, indicators=["ema", "macd", "donchian"], regime_df=bear)
        self.assertEqual(m["total_trades"], 0)
        self.assertEqual(m["blocked_by_regime"], 1)      # was one per blocked bar

    def test_flat_and_no_agreement_says_no_buy_not_sell(self):
        from core_analysis.services import sop_strategy as s
        df = self._frame([100 * 0.99 ** i for i in range(300)])
        m, _, _ = s.run_sop_combined_simulation(df, indicators=["ema", "macd", "donchian"])
        self.assertEqual(m["signal"]["pure_action"], "NO BUY")
        self.assertEqual(m["signal"]["action"], "WAIT")

    def test_min_agree_override_is_reported(self):
        from core_analysis.services import sop_strategy as s
        df = self._rising()
        m, _, _ = s.run_sop_combined_simulation(df, min_agree=1)
        self.assertEqual(m["min_agree"], 3)
        self.assertIn("floor is 3", m["min_agree_note"])
        m, _, _ = s.run_sop_combined_simulation(df, indicators=["ema", "macd", "donchian"], min_agree=5)
        self.assertEqual(m["min_agree"], 3)
        self.assertIn("only 3 indicators", m["min_agree_note"])
        m, _, _ = s.run_sop_combined_simulation(df, min_agree=3)
        self.assertEqual(m["min_agree_note"], "")


class ConcentratedFlowTests(SimpleTestCase):
    """Broker Grip: netting, block / non-equity exclusion, floor."""

    def test_churn_cancels_so_a_round_tripping_broker_is_not_a_buyer(self):
        from core_analysis.services.concentrated_flow import symbol_concentration

        # Broker 1 bought 900 and sold 800 (net +100); broker 2 net +400 is the real buyer.
        buy = {1: [900.0, 90_000.0], 2: [400.0, 40_000.0], 3: [100.0, 10_000.0]}
        sell = {1: [800.0, 80_000.0], 4: [300.0, 30_000.0], 5: [300.0, 30_000.0]}
        m = symbol_concentration(buy, sell)
        self.assertEqual(m["buy"]["brokers"][0]["broker"], 2)
        self.assertEqual(m["buy"]["brokers"][0]["net"], 400)
        self.assertEqual(m["transfer"], 42.9)          # pool 600 / gross 1400
        self.assertFalse(m["block"])

    def test_matched_block_is_flagged(self):
        from core_analysis.services.concentrated_flow import symbol_concentration

        m = symbol_concentration({1: [1000.0, 1e5]}, {2: [1000.0, 1e5]})
        self.assertTrue(m["block"])

    def _agg(self):
        buy = {
            "AAA": {1: [8000.0, 8e6], 2: [1500.0, 1.5e6], 3: [500.0, 5e5]},
            "AAAPO": {1: [8000.0, 8e6], 2: [2000.0, 2e6]},
            "THIN": {1: [90.0, 9_000.0], 2: [10.0, 1_000.0]},
        }
        sell = {
            "AAA": {b: [1000.0, 1e6] for b in range(10, 20)},
            "AAAPO": {b: [1000.0, 1e6] for b in range(10, 20)},
            "THIN": {b: [10.0, 1_000.0] for b in range(10, 20)},
        }
        sector = {"AAA": "Hydro Power", "AAAPO": "Hydro Power", "THIN": "Hydro Power"}
        return {"dates": ["2026-12-10"], "buy": buy, "sell": sell, "sector": sector}

    def test_scan_flags_buying_and_drops_promoter_and_thin_scrips(self):
        from core_analysis.services import concentrated_flow as cf

        with patch.object(cf.ba, "_window_aggregate", return_value=self._agg()), \
             patch.object(cf.ba, "get_latest_trading_date", return_value="2026-12-10"), \
             patch.object(cf.ba, "_range_generation", return_value="t1"), \
             patch.object(cf.ba, "_company_names", return_value={"AAA": "A", "THIN": "T"}), \
             patch.object(cf.acc, "_non_equity_symbols", return_value=set()), \
             patch.object(cf, "_single_session_changes", return_value={"AAA": 1.5}), \
             patch.object(cf.cache, "get", return_value=None), \
             patch.object(cf.cache, "set"):
            d = cf.concentrated_flow("today")

        self.assertEqual([r["symbol"] for r in d["buy"]], ["AAA"])
        self.assertEqual(d["sell"], [])                 # selling is spread over 10 brokers
        row = d["buy"][0]
        self.assertEqual(row["brokers"][0]["broker"], 1)
        self.assertEqual(row["grip"], 95.0)             # (8000+1500) / 10000
        self.assertEqual(row["price_chg"], 1.5)
        self.assertEqual(d["skipped"]["instrument"], 1)  # AAAPO
        self.assertEqual(d["skipped"]["turnover"], 1)    # THIN


class AccumulationReadingTests(SimpleTestCase):
    def _row(self, **kw):
        row = {"band": "distribution", "sell_hhi": 4755, "sellers_n": 12, "buyers_n": 30,
               "top1_pct": 52.1, "absorb_pct": 29.3, "group_n": 1, "price_chg_pct": -2.19}
        row.update(kw)
        return row

    def test_distribution_with_concentrated_buying_does_not_claim_dispersed(self):
        from core_analysis.services.accumulation import _reading

        text = _reading(self._row())
        self.assertNotIn("dispersed", text)
        self.assertIn("one broker did 52.1% of the net buying", text)
        self.assertIn("Net selling is concentrated", text)

    def test_distribution_with_spread_buying_and_selling(self):
        from core_analysis.services.accumulation import _reading

        text = _reading(self._row(top1_pct=12.0, sell_hhi=900))
        self.assertIn("Net selling is spread out", text)
        self.assertIn("spread across 30 brokers", text)


class ConcentratedFlowWarningTests(SimpleTestCase):
    def _run(self, n_dates, price_chg, buy=None):
        from core_analysis.services import concentrated_flow as cf

        buy = buy or {"AAA": {b: [1000.0, 1e8] for b in range(10, 20)}}      # Rs 100 crore: clears any floor
        sell = {"AAA": {1: [8000.0, 8e8], 2: [1500.0, 1.5e8], 3: [500.0, 5e7]}}
        import datetime as _dt
        base = _dt.date(2026, 1, 1)
        dates = [(base + _dt.timedelta(days=i)).isoformat() for i in range(n_dates)]
        agg = {"dates": dates, "buy": buy, "sell": sell, "sector": {"AAA": "Hydro Power"}}
        day = {"buy": buy, "sell": sell, "sector": {"AAA": "Hydro Power"}}
        with patch.object(cf.ba, "_window_aggregate", return_value=agg), \
             patch.object(cf.ba, "get_day_aggregate", return_value=day), \
             patch.object(cf.ba, "get_latest_trading_date", return_value=dates[-1]), \
             patch.object(cf.ba, "_range_generation", return_value="t"), \
             patch.object(cf.ba, "_company_names", return_value={"AAA": "A"}), \
             patch.object(cf.ba, "_window_close_changes", return_value={"AAA": price_chg}), \
             patch.object(cf, "_previous_session", return_value="2025-12-31"), \
             patch.object(cf.acc, "_non_equity_symbols", return_value=set()), \
             patch.object(cf.cache, "get", return_value=None), \
             patch.object(cf.cache, "set"):
            return cf.concentrated_flow("1m")

    def test_month_of_selling_with_falling_price_is_a_warning(self):
        d = self._run(19, -3.0)
        self.assertTrue(d["sell"][0]["warning"])
        self.assertEqual(d["sell"][0]["lead_days"], 19)
        self.assertIn("evidence", d)

    def test_short_window_or_rising_price_is_not_a_warning(self):
        self.assertFalse(self._run(5, -3.0)["sell"][0]["warning"])
        self.assertFalse(self._run(19, 2.0)["sell"][0]["warning"])

    def test_long_ranges_get_no_warning_tag(self):
        # Only month-like windows were backtested; a 3-month range is untested.
        self.assertFalse(self._run(60, -3.0)["sell"][0]["warning"])

    def test_two_sided_stock_goes_to_transfers_not_both_lists(self):
        # Two buyers take everything the three sellers gave: both sides concentrated.
        buy = {"AAA": {17: [7000.0, 7e8], 4: [3000.0, 3e8]}}
        d = self._run(19, -3.0, buy=buy)
        self.assertEqual(d["buy"], [])
        self.assertEqual(d["sell"], [])
        self.assertEqual(len(d["transfers"]), 1)
        t = d["transfers"][0]
        self.assertEqual(t["symbol"], "AAA")
        self.assertEqual([b["broker"] for b in t["sell"]["brokers"]][:1], [1])
        self.assertEqual([b["broker"] for b in t["buy"]["brokers"]][:1], [17])

    def test_evidence_has_audited_structure(self):
        ev = self._run(19, -3.0)["evidence"]
        for key in ("warning", "sell", "buy", "two_sided"):
            self.assertIn(key, ev)
        for key in ("ret_20", "ret_20_typical", "beat_typical", "ret_60", "t_20"):
            self.assertIn(key, ev["sell"]["rows"][0])


class PortfolioReviewFixTests(TestCase):
    """Regression tests for the 2026-12-11 My Portfolio review."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="pfreview", email="pfreview@example.com", password="StrongPass123!"
        )
        self.client.force_login(self.user)

    # ── imports ─────────────────────────────────────────────────────────────
    def test_repeated_symbol_quantities_are_summed(self):
        from core_analysis.portfolio_views import parse_holdings_csv

        rows, _ = parse_holdings_csv("Scrip,Current Balance\nNABIL,100\nNABIL,50\nNICA,10\n")
        qty = {r["symbol"]: r["quantity"] for r in rows}
        self.assertEqual(qty, {"NABIL": 150, "NICA": 10})

    def test_title_row_mentioning_scrip_is_not_taken_as_header(self):
        from core_analysis.portfolio_views import parse_holdings_csv

        rows, _ = parse_holdings_csv(
            "Description: Scrip-wise holdings report\nS.N,Scrip,Current Balance\n1,NABIL,100\n")
        self.assertEqual([(r["symbol"], r["quantity"]) for r in rows], [("NABIL", 100)])

    def test_repeated_wacc_rows_merge_quantity_weighted(self):
        from core_analysis.portfolio_views import _normalize_wacc_table

        rows, _ = _normalize_wacc_table([
            ["Scrip Name", "WACC Calculated Quantity", "WACC Rate", "Total Cost of Capital"],
            ["NABIL", "100", "400", "40000"],
            ["NABIL", "100", "600", "60000"],
        ])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["quantity"], 200)
        self.assertAlmostEqual(rows[0]["wacc_rate"], 500.0)

    def test_xlsx_without_dimension_tag_still_imports(self):
        import io, re as _re, zipfile
        from openpyxl import Workbook
        from core_analysis.portfolio_views import _table_from_excel

        wb = Workbook()
        ws = wb.active
        ws.append(["Scrip", "Current Balance"])
        ws.append(["NABIL", 100])
        buf = io.BytesIO(); wb.save(buf)
        src, out = zipfile.ZipFile(io.BytesIO(buf.getvalue())), io.BytesIO()
        with zipfile.ZipFile(out, "w") as dst:
            for item in src.infolist():
                data = src.read(item.filename)
                if item.filename.startswith("xl/worksheets/sheet"):
                    data = _re.sub(rb"<dimension[^>]*/>", b"", data)
                dst.writestr(item, data)
        table = _table_from_excel(out.getvalue())
        self.assertIn(["NABIL", 100], [row[:2] for row in table])

    def test_create_does_not_take_over_default_portfolio_with_a_ledger(self):
        from core_analysis.models import BrokerLedgerImport

        self.client.get(reverse("portfolio"))
        default = Portfolio.objects.get(user=self.user)
        BrokerLedgerImport.objects.create(portfolio=default, source_name="mine.pdf", file_sha256="x" * 64)
        upload = SimpleUploadedFile(
            "spouse.csv", b"Scrip,Current Balance\nNABIL,10\n", content_type="text/csv")
        self.client.post(reverse("portfolio_manage"), {
            "action": "create", "portfolio_type": Portfolio.PERSONAL,
            "name": "Spouse", "file": upload})
        default.refresh_from_db()
        self.assertEqual(Portfolio.objects.filter(user=self.user).count(), 2)
        self.assertNotEqual(default.name, "Spouse")
        self.assertEqual(default.ledger_imports.count(), 1)

    # ── analytics ───────────────────────────────────────────────────────────
    def test_adjusted_series_does_not_book_a_bonus_as_a_crash(self):
        d = [date(2026, 9, k) for k in (1, 2, 3)]
        # Day 2: 25% bonus ex-date — raw close 1000 → 805, NEPSE previous_close re-based to 800.
        adj = portfolio_analytics._adjusted_series(
            [(d[0], 1000.0, 990.0), (d[1], 805.0, 800.0), (d[2], 810.0, 805.0)])
        rets = portfolio_analytics._returns(adj)
        self.assertAlmostEqual(rets[d[1]], 805 / 800 - 1)        # +0.6%, not −19.5%
        self.assertAlmostEqual(rets[d[2]], 810 / 805 - 1)

    def _price(self, sym, d, close, prev, api_id):
        from django.utils import timezone as djtz
        from core_analysis.models import NepseDailyStockPrice
        NepseDailyStockPrice.objects.create(
            api_id=api_id, business_date=d, security_id=sym, symbol=sym, security_name=sym,
            open_price=close, high_price=close, low_price=close, close_price=close,
            previous_close=prev, average_traded_price=close, total_traded_quantity=100,
            total_traded_value=close * 100, total_trades=1, market_capitalization=0,
            fifty_two_week_high=close, fifty_two_week_low=close, last_updated_time=djtz.now())

    def test_day_move_is_zero_for_a_holding_that_did_not_trade_today(self):
        from django.core.cache import cache
        from core_analysis.models import Holding

        self._price("AAA", date(2026, 12, 9), 110, 100, 1)   # AAA last traded yesterday, +10
        self._price("BBB", date(2026, 12, 9), 50, 50, 2)
        self._price("BBB", date(2026, 12, 10), 55, 50, 3)     # BBB traded today, +5
        pf = Portfolio.objects.create(user=self.user, name="T")
        Holding.objects.create(portfolio=pf, symbol="AAA", quantity=10)
        Holding.objects.create(portfolio=pf, symbol="BBB", quantity=10)
        cache.clear()
        rows = {r["symbol"]: r for r in portfolio_analytics.build_portfolio_payload(pf)["rows"]}
        self.assertEqual(rows["AAA"]["day_pl"], 0.0)
        self.assertFalse(rows["AAA"]["traded_today"])
        self.assertEqual(rows["BBB"]["day_pl"], 50.0)
        self.assertTrue(rows["BBB"]["traded_today"])


class BulkKittaTests(TestCase):
    """Bulk kitta: contracts -> orders (services/bulk_orders.py) and the live sync from NEPSE-API."""

    def _t(self, n, sym, b, s, q, r, t="12:47:34"):
        return (2026121404000000 + n, sym, b, s, q, r, t)

    def test_sweep_with_one_seller_is_a_confirmed_sell(self):
        from core_analysis.services.bulk_orders import group_orders

        trades = [self._t(1, "UNHPL", 58, 41, 60, 391.3), self._t(2, "UNHPL", 36, 41, 1000, 391.1),
                  self._t(3, "UNHPL", 43, 41, 5045, 390.0)]
        (o,) = group_orders(trades)
        self.assertEqual((o["side"], o["likely"], o["broker"], o["kitta"], o["contracts"]), ("sell", False, 41, 6105, 3))
        self.assertEqual((o["rate_from"], o["rate_to"]), (391.3, 390.0))

    def test_next_second_starts_a_new_order(self):
        # 2026-12-14 NIMB: …5382 shares buyer 42 with the 14:23:16 order but is broker 28's sell at 14:23:20.
        from core_analysis.services.bulk_orders import group_orders

        trades = [self._t(80, "NIMB", 42, 1, 25, 213.5, "14:23:16"), self._t(81, "NIMB", 42, 45, 1086, 213.5, "14:23:16"),
                  self._t(82, "NIMB", 42, 28, 1034, 213.0, "14:23:20"), self._t(83, "NIMB", 38, 28, 1000, 213.0, "14:23:20"),
                  self._t(84, "NIMB", 44, 28, 7966, 212.8, "14:23:20")]
        a, b = group_orders(trades)
        self.assertEqual((a["side"], a["broker"], a["kitta"]), ("buy", 42, 1111))
        self.assertEqual((b["side"], b["broker"], b["kitta"], b["likely"]), ("sell", 28, 10000, False))

    def test_single_contract_side_is_likely_from_the_tick(self):
        from core_analysis.services.bulk_orders import group_orders

        trades = [self._t(1, "AAA", 1, 2, 10, 100.0, "11:00:00"), self._t(3, "AAA", 3, 4, 9000, 101.0, "11:00:05"),
                  self._t(5, "AAA", 5, 6, 9000, 101.0, "11:00:09")]
        _, up, same = group_orders(trades)
        self.assertEqual((up["side"], up["likely"]), ("buy", True))        # uptick
        self.assertEqual((same["side"], same["likely"]), ("buy", True))    # unchanged: previous direction

    def test_without_brokers_groups_by_number_and_second(self):
        from core_analysis.services.bulk_orders import group_orders

        trades = [self._t(1, "AAA", None, None, 100, 50.0), self._t(2, "AAA", None, None, 100, 49.5),
                  self._t(3, "BBB", None, None, 100, 10.0)]
        a, b = group_orders(trades, has_brokers=False)
        self.assertEqual((a["contracts"], a["side"], a["likely"], a["broker"]), (2, "sell", True, None))
        self.assertEqual(b["symbol"], "BBB")

    def test_api_company_table_and_held_flag(self):
        from core_analysis.models import Holding, LiveFloorsheetTrade, Portfolio

        day = date(2026, 12, 15)
        at = datetime(2026, 12, 15, 12, 0, tzinfo=timezone(timedelta(hours=5, minutes=45)))
        for i, (b, s, q, r) in enumerate([(5, 41, 3000, 391.3), (6, 41, 3000, 390.0), (9, 9, 50, 390.0)]):
            LiveFloorsheetTrade.objects.create(contract_id=str(2026121501000001 + i), business_date=day, trade_time=at,
                                               symbol="UNHPL", rate=r, quantity=q, amount=q * r, buyer=b, seller=s)
        user = get_user_model().objects.create_user(username="bk", password="StrongPass123!")
        pf = Portfolio.objects.create(user=user, name="P")
        Holding.objects.create(portfolio=pf, symbol="UNHPL", quantity=10)
        self.client.force_login(user)
        d = self.client.get("/floorsheet/api/bulk-kitta/?date=2026-12-15&min=5000").json()
        self.assertTrue(d["ok"])
        (c,) = d["companies"]
        self.assertEqual((c["symbol"], c["sell_kitta"], c["sell_orders"], c["net_kitta"], c["signal"], c["held"]),
                         ("UNHPL", 6000, 1, -6000, "sell", True))
        self.assertAlmostEqual(c["of_day"], 99.2, places=1)
        self.assertEqual(d["recent"][0]["contracts"], 2)
        self.assertEqual(self.client.get("/floorsheet/api/bulk-kitta/?date=bad").status_code, 400)

    def test_sync_reads_nepse_api_and_closes_the_backfill_gap(self):
        from core_analysis.models import LiveFloorsheetTrade
        from core_analysis.services import live_floorsheet as lf

        def row(n):
            return {"contract_id": 2026121501000000 + n, "business_date": "2026-12-15",
                    "trade_time": f"2026-12-15T11:00:{n:02d}.5", "symbol": "NABIL", "buyer": 1, "seller": 2,
                    "quantity": 10, "rate": 500.0, "amount": 5000.0}
        store = {"rows": [row(3), row(4)]}

        class Resp:
            def __init__(self, data):
                self.data = data
            def json(self):
                return self.data
            def raise_for_status(self):
                pass

        class S:
            def get(self, url, params=None, timeout=None):
                if url.endswith("/LiveFloorSheetStatus"):
                    return Resp({"business_date": "2026-12-15", "trades_stored": len(store["rows"]), "state": "live"})
                after = (params or {}).get("after_contract")
                rows = sorted((r for r in store["rows"] if after is None or r["contract_id"] > after),
                              key=lambda r: r["contract_id"])
                return Resp({"rows": rows, "next_after_contract": rows[-1]["contract_id"] if rows else after})

        self.assertEqual(lf.poll_api(S(), log=lambda *a: None)["new"], 2)
        store["rows"] += [row(1), row(2), row(5)]          # backfilled older trades + one new
        self.assertEqual(lf.poll_api(S(), log=lambda *a: None)["new"], 3)
        self.assertEqual(LiveFloorsheetTrade.objects.count(), 5)
        t = LiveFloorsheetTrade.objects.get(contract_id="2026121501000001")
        self.assertEqual((t.buyer, t.seller), (1, 2))
        self.assertEqual(t.trade_time.astimezone(timezone(timedelta(hours=5, minutes=45))).strftime("%H:%M:%S"), "11:00:01")

    def test_office_feed_z_suffix_is_nepal_time(self):
        from core_analysis.services import live_floorsheet as lf

        p = lf.parse_row({"contract_id": "1", "stock_symbol": "ADBL", "trade_time": "2026-12-11T14:56:59.209305Z",
                          "business_date": "2026-12-11"})
        self.assertEqual(p["trade_time"].astimezone(lf.NPT).strftime("%H:%M"), "14:56")


class IndexContributorsTests(TestCase):
    """Our own index points: listed shares x price move / divisor."""

    def setUp(self):
        from core_analysis.models import ListedShares
        ListedShares.objects.create(symbol="AAA", listed_shares=1_000_000, sector="Banks", instrument="EQ")
        ListedShares.objects.create(symbol="BBB", listed_shares=3_000_000, sector="Hydro", instrument="EQ")
        ListedShares.objects.create(symbol="CCC", listed_shares=2_000_000, sector="Hydro", instrument="EQ")
        ListedShares.objects.create(symbol="MFX", listed_shares=9_000_000, sector="Mutual Fund", instrument="MF")

    def test_points_add_up_to_the_index_move(self):
        from core_analysis.services import index_contributors as ic
        # previous market cap = 1e6*100 + 3e6*200 + 2e6*50 = 800e6; index 2000 -> divisor 400,000
        prices = {"AAA": (110.0, 100.0), "BBB": (190.0, 200.0), "CCC": (50.0, 50.0), "MFX": (12.0, 10.0)}
        with patch.object(ic, "MIN_STOCKS", 1):
            out = ic.compute(date(2026, 12, 15), prices, 2000.0, None)
        pts = {r["symbol"]: r["points"] for r in out["all"]}
        self.assertAlmostEqual(pts["AAA"], 25.0)           # 1e6 x 10 / 4e5
        self.assertAlmostEqual(pts["BBB"], -75.0)          # 3e6 x -10 / 4e5
        self.assertNotIn("CCC", pts)                       # unchanged price: no points
        self.assertNotIn("MFX", pts)                       # mutual funds are not in the NEPSE index
        self.assertEqual(out["index"]["value"], 1950.0)
        self.assertEqual(out["check"]["computed_change"], -50.0)
        self.assertEqual(out["sectors"]["negative"], [{"sector": "Hydro", "points": -75.0}])
        self.assertEqual([r["symbol"] for r in out["positive"]], ["AAA"])

    def test_untraded_stock_keeps_its_last_close_in_the_divisor(self):
        from core_analysis.models import NepseDailyStockPrice
        from core_analysis.services import index_contributors as ic
        NepseDailyStockPrice.objects.create(
            api_id=1, business_date=date(2026, 12, 14), security_id="1", symbol="CCC", security_name="C",
            open_price=50, high_price=50, low_price=50, close_price=50, previous_close=50,
            average_traded_price=50, total_traded_quantity=1, total_traded_value=50, total_trades=1,
            market_capitalization=0, fifty_two_week_high=50, fifty_two_week_low=50,
            last_updated_time=datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc))
        prices = {"AAA": (110.0, 100.0), "BBB": (200.0, 200.0)}       # CCC did not trade
        with patch.object(ic, "MIN_STOCKS", 1):
            out = ic.compute(date(2026, 12, 15), prices, 2000.0, 2025.0)
        self.assertAlmostEqual(out["all"][0]["points"], 25.0)
        self.assertEqual(out["check"]["gap"], 0.0)

    def test_not_ready_without_share_counts(self):
        from core_analysis.services import index_contributors as ic
        self.assertIsNone(ic.compute(date(2026, 12, 15), {"AAA": (110.0, 100.0)}, 2000.0, None))


class IndexContributorsPromoterTests(TestCase):
    def test_promoter_share_security_is_not_counted_twice(self):
        from core_analysis.models import ListedShares
        from core_analysis.services import index_contributors as ic
        ListedShares.objects.create(symbol="NIMB", listed_shares=300, instrument="EQ", security_name="Bank Limited")
        ListedShares.objects.create(symbol="NIMBPO", listed_shares=180, instrument="EQ",
                                    security_name="Bank Ltd. Promoter Share")
        self.assertEqual(set(ic._universe()), {"NIMB"})


class IndexContributorsLateIndexTests(TestCase):
    """The official index often lands after the prices: compute from yesterday's close."""

    def test_points_without_todays_index(self):
        from core_analysis.models import ListedShares, NepseDailyStockPrice, NepseMarketIndex
        from core_analysis.services import index_contributors as ic
        ListedShares.objects.create(symbol="AAA", listed_shares=1_000_000, instrument="EQ")
        common = dict(open_index=0, high_index=0, low_index=0, absolute_change=0, percentage_change=0,
                      turnover_values=0, turnover_volume=0, total_transaction=0,
                      number_52_weeks_high=0, number_52_weeks_low=0,
                      created_at=datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc))
        NepseMarketIndex.objects.create(api_id=1, business_date=date(2026, 12, 14),
                                        sector_name="NEPSE INDEX", close_index=1000, **common)
        NepseDailyStockPrice.objects.create(
            api_id=1, business_date=date(2026, 12, 15), security_id="1", symbol="AAA", security_name="A",
            open_price=100, high_price=110, low_price=100, close_price=110, previous_close=100,
            average_traded_price=105, total_traded_quantity=1, total_traded_value=110, total_trades=1,
            market_capitalization=0, fifty_two_week_high=110, fifty_two_week_low=90,
            last_updated_time=datetime(2026, 12, 15, 15, 0, tzinfo=timezone.utc))
        with patch.object(ic, "MIN_STOCKS", 1):
            out = ic.compute(*ic._eod())
        self.assertEqual(out["date"], "2026-12-15")
        self.assertAlmostEqual(out["check"]["computed_change"], 100.0)     # 1e6 x 10 / (1e8 / 1000)
        self.assertIsNone(out["check"]["official_change"])
        self.assertEqual(out["index"]["value"], 1100.0)


class BulkKittaSessionDayTests(TestCase):
    """Bulk Kitta shows today's session from the 10:45 pre-open, not yesterday's."""

    def _trade(self, day, cid):
        from core_analysis.models import LiveFloorsheetTrade
        LiveFloorsheetTrade.objects.create(
            contract_id=cid, business_date=day, trade_time=datetime(day.year, day.month, day.day, 9, 0, tzinfo=timezone.utc),
            symbol="AAA", quantity=10, rate=Decimal("100"), amount=Decimal("1000"), raw={})

    def _at(self, day, hh, mm):
        from core_analysis.services.live_floorsheet import NPT
        return datetime(day.year, day.month, day.day, hh, mm, tzinfo=NPT)

    def test_switches_to_today_at_pre_open(self):
        from core_analysis.services import bulk_orders as bo
        self._trade(date(2026, 12, 15), 1)                       # Tuesday's session
        wed = date(2026, 12, 16)
        self.assertEqual(bo.session_day(self._at(wed, 10, 30)), date(2026, 12, 15))   # before the open
        self.assertEqual(bo.session_day(self._at(wed, 10, 45)), wed)                  # pre-open: new day
        self._trade(wed, 2)
        self.assertEqual(bo.session_day(self._at(wed, 14, 0)), wed)

    def test_holiday_falls_back_to_last_session(self):
        from core_analysis.services import bulk_orders as bo
        self._trade(date(2026, 12, 15), 1)
        wed = date(2026, 12, 16)                                 # no trades all morning
        self.assertEqual(bo.session_day(self._at(wed, 11, 0)), wed)
        self.assertEqual(bo.session_day(self._at(wed, 12, 0)), date(2026, 12, 15))
        sat = date(2026, 12, 19)
        self.assertEqual(bo.session_day(self._at(sat, 12, 0)), date(2026, 12, 15))

    def test_empty_new_day_is_ok(self):
        from core_analysis.services import bulk_orders as bo
        out = bo.bulk_kitta(day=date(2026, 12, 16))
        self.assertTrue(out["ok"])
        self.assertEqual((out["contracts"], out["companies"], out["recent"]), (0, [], []))


class MarketRadarScanTests(TestCase):
    """Market Radar replays trades against each stock's own baseline (pure function: scan)."""

    def _base(self, **kw):
        b = {"sessions": 20, "avg_vol": 10_000, "avg_move": 1.0, "hi20": 110.0, "lo20": 95.0,
             "hi52": 130.0, "lo52": 80.0, "prev": 100.0}
        b.update(kw)
        return {"AAA": b}

    def _scan(self, trades, **kw):
        from core_analysis.services import market_radar as mr
        curve = [1.0] * (mr.SESSION_END - mr.SESSION_START + 1)      # flat: expected = avg_vol all day
        return mr.scan(trades, self._base(**kw), curve)

    def test_volume_jump_fires_only_highest_level_once(self):
        alerts, stocks = self._scan([("AAA", 60_000, 100.0, "11:00:00"), ("AAA", 100, 100.0, "11:01:00")])
        vol = [a for a in alerts if a["type"] == "volume"]
        self.assertEqual([a["text"][:3] for a in vol], ["5x "])
        self.assertEqual(stocks["AAA"]["vol_x"], 6.0)

    def test_illiquid_stock_gets_no_volume_alert(self):
        alerts, _ = self._scan([("AAA", 15_000, 100.0, "11:00:00")], avg_vol=100)   # Rs 15 lakh < 20 lakh
        self.assertFalse([a for a in alerts if a["type"] == "volume"])

    def test_20_day_breakout_needs_volume_52_week_does_not(self):
        alerts, _ = self._scan([("AAA", 10, 111.0, "11:00:00")], prev=106.0)        # tiny trade above hi20
        self.assertFalse([a for a in alerts if a["type"] == "breakout"])
        alerts, _ = self._scan([("AAA", 30_000, 111.0, "11:00:00")], prev=106.0)
        self.assertEqual([a["text"][:10] for a in alerts if a["type"] == "breakout"], ["Above its "])
        alerts, _ = self._scan([("AAA", 10, 105.0, "11:00:00")], hi52=104.0, hi20=104.0, prev=100.0)
        self.assertEqual([a["text"][:13] for a in alerts if a["type"] == "level52"], ["New 52-week h"])
        alerts, _ = self._scan([("AAA", 10, 104.2, "11:00:00")], hi52=104.0, hi20=104.0, prev=100.0)
        self.assertFalse([a for a in alerts if a["type"] == "level52"])             # only 0.2% past: noise

    def test_move_and_circuit(self):
        alerts, _ = self._scan([("AAA", 30_000, 104.0, "11:00:00"), ("AAA", 30_000, 109.9, "12:00:00")])
        kinds = [a["type"] for a in alerts]
        self.assertEqual(kinds.count("move"), 1)                                     # once per direction
        self.assertIn("circuit", kinds)

    def test_unadjusted_previous_close_is_skipped(self):
        # Bonus book-close: trades at 70 against a stale previous close of 100 (beyond the 10% circuit).
        alerts, stocks = self._scan([("AAA", 30_000, 70.0, "11:00:00")], lo52=75.0, lo20=90.0)
        self.assertFalse([a for a in alerts if a["type"] in ("move", "circuit", "breakout", "level52")])
        self.assertIsNone(stocks["AAA"]["change"])
        self.assertTrue(stocks["AAA"]["adjusted"])

    def test_five_minute_burst(self):
        trades = [("AAA", 15_000, 100.0, "11:00:00"), ("AAA", 4_000, 100.0, "12:00:00"),
                  ("AAA", 4_000, 101.0, "12:02:00"), ("AAA", 4_000, 102.5, "12:04:00")]
        from core_analysis.services import market_radar as mr
        n = mr.SESSION_END - mr.SESSION_START + 1
        curve = [min(1.0, (m + 1) / n) for m in range(n)]
        alerts, _ = mr.scan(trades, self._base(), curve)
        burst = [a for a in alerts if a["type"] == "burst"]
        self.assertEqual(len(burst), 1)
        self.assertEqual(burst[0]["time"], "12:04:00")

    def test_api_empty_day(self):
        resp = self.client.get("/floorsheet/api/radar/?date=2026-12-16")
        d = resp.json()
        self.assertTrue(d["ok"])
        self.assertEqual((d["contracts"], d["alerts"], d["hot"]), (0, [], []))
        self.assertEqual(self.client.get("/floorsheet/api/radar/?date=bad").status_code, 400)


class MarketRadarAdjustedPrevTests(TestCase):
    def test_official_previous_close_fixes_change_and_blocks_levels(self):
        from core_analysis.services import market_radar as mr
        base = {"AAA": {"sessions": 20, "avg_vol": 10_000, "avg_move": 1.0, "hi20": 560.0, "lo20": 540.0,
                        "hi52": 600.0, "lo52": 530.0, "prev": 566.0}}
        curve = [1.0] * (mr.SESSION_END - mr.SESSION_START + 1)
        # Book close: NEPSE adjusted 566 -> 515.45; trading at 515.5 is flat, not -8.9%.
        alerts, stocks = mr.scan([("AAA", 30_000, 515.5, "11:00:00")], base, curve, prev_override={"AAA": 515.45})
        self.assertAlmostEqual(stocks["AAA"]["change"], 0.01, places=2)
        self.assertTrue(stocks["AAA"]["adjusted"])
        self.assertFalse([a for a in alerts if a["type"] in ("move", "breakout", "level52")])


class LiveBrokerDayTests(TestCase):
    """Today's broker numbers (filled in after the close) feed the broker tabs before the official sync."""

    def _trades(self, day, n, brokers=True):
        from core_analysis.models import LiveFloorsheetTrade
        LiveFloorsheetTrade.objects.bulk_create([LiveFloorsheetTrade(
            contract_id=f"{day:%Y%m%d}{i:08d}", business_date=day,
            trade_time=datetime(day.year, day.month, day.day, 8, 0, tzinfo=timezone.utc),
            symbol="AAA" if i % 2 else "BBB", quantity=10, rate=Decimal("100"), amount=Decimal("1000"),
            buyer=(41 if i % 3 else 58) if brokers else None, seller=(58 if brokers else None), raw={})
            for i in range(n)])

    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    def test_day_counts_only_once_brokers_are_in(self):
        from core_analysis.services import broker_analytics as ba
        d = date(2026, 12, 16)
        self._trades(d, 1200, brokers=False)
        self.assertIsNone(ba.live_broker_day())
        from core_analysis.models import LiveFloorsheetTrade
        LiveFloorsheetTrade.objects.filter(business_date=d).update(buyer=41, seller=58)
        from django.core.cache import cache
        cache.clear()
        self.assertEqual(ba.live_broker_day(), "2026-12-16")
        self.assertEqual(ba.get_latest_trading_date(), "2026-12-16")

    def test_live_day_aggregate(self):
        from core_analysis.services import broker_analytics as ba
        self._trades(date(2026, 12, 16), 1200)
        buy, sell, _sector = ba._aggregate_day("2026-12-16")
        self.assertEqual(sum(q for b in buy.values() for q, _a in b.values()), 12_000)
        self.assertEqual(sell["AAA"][58][0], 6_000)

    def test_fill_brokers_from_collector_rows(self):
        from core_analysis.models import LiveFloorsheetTrade
        from core_analysis.services import live_floorsheet as lf
        self._trades(date(2026, 12, 16), 3, brokers=False)
        missing = dict(LiveFloorsheetTrade.objects.values_list("contract_id", "pk"))
        rows = [{"contract_id": int(c), "business_date": "2026-12-16", "symbol": "AAA", "quantity": 10,
                 "rate": 100, "amount": 1000, "buyer": 44, "seller": 33} for c in list(missing)[:2]]
        self.assertEqual(lf._fill_brokers(rows, missing), 2)
        self.assertEqual(LiveFloorsheetTrade.objects.filter(buyer=44, seller=33).count(), 2)
        self.assertEqual(len(missing), 1)

    def test_poll_window_runs_past_the_close(self):
        from core_analysis.services import live_floorsheet as lf
        wed = datetime(2026, 12, 16, 15, 20, tzinfo=lf.NPT)
        self.assertTrue(lf.poll_window(wed))
        self.assertFalse(lf.market_open(wed))
        self.assertFalse(lf.poll_window(datetime(2026, 12, 16, 15, 45, tzinfo=lf.NPT)))


class MutualFundPublicStatementTests(TestCase):
    """The public feed's statementnav lands in MutualFundStatementItem."""

    def test_statements_stored_by_month_end(self):
        from core_analysis.models import MutualFundStatementItem as S
        from core_analysis.services import mutual_fund_public_api as api
        fmt = [{"MySqlColumnName": c, "WorkSheetColumnName": n} for c, n in [
            ("Investments", "INVESTMENTS"), ("FundSupervisorFee1", "Fund Supervisor Fee"),
            ("NavPerUnit", "NAV per Unit"), ("IncomeStatement", "INCOME STATEMENT"),
            ("FundSupervisorFee2", "Fund Supervisor Fee"), ("NetIncome", "Net Income")]]
        detail = {
            "holdings_monthly": {"months": [
                {"month_label": "Kartik 2083", "period_ad": "2026-11-16"}]},
            "statementnav": {"data": {"format": fmt, "statementnav": [
                {"Date": "2026-11-16", "Investments": 100.5, "FundSupervisorFee1": 1,
                 "NavPerUnit": 10.03, "FundSupervisorFee2": 2, "NetIncome": -5},
                {"Date": "2026-11-20", "Investments": 999}]}},   # no month end: skipped
        }
        self.assertEqual(api._store_statements("XMF", detail), ["Kartik 2083"])
        got = {(r.fs_type, r.item_name): float(r.amount)
               for r in S.objects.filter(symbol="XMF", period="Kartik 2083")}
        self.assertEqual(got, {
            ("BS", "INVESTMENTS"): 100.5, ("BS", "Fund Supervisor Fee"): 1.0,
            ("BS", "NAV per Unit"): 10.03, ("IS", "Fund Supervisor Fee"): 2.0,
            ("IS", "Net Income"): -5.0})


class NrbMonthlyParserTests(TestCase):
    """NRB bank-wise sheets: nesting, label cleanup, month-on-month P&L."""

    def test_clean_keeps_numbers_that_are_not_numbering(self):
        from core_analysis.services.nrb_monthly import _clean
        self.assertEqual(_clean("                    1.1.2.2  3 to 6 months Fixed Account"),
                         "3 to 6 months Fixed Account")
        self.assertEqual(_clean(_clean("1.1.2.2  3 to 6 months")), "3 to 6 months")
        self.assertEqual(_clean("a. Paid-up Capital"), "Paid-up Capital")
        self.assertEqual(_clean("e  Non Residents"), "Non Residents")

    def test_balance_sheet_paths(self):
        from core_analysis.services.nrb_monthly import parse_bankwise
        rows = [
            (None, None, "Amt in Mn of Rs"),
            (None, "S.N.", "BFI Name", "AAA", "BBB"),
            (None, None, "Liabilities"),
            (None, 5, "Other Liabilities", 40, 4),
            (None, None, "      1. Sundry Creditors", 1, 0),
            (None, None, "      2. Loan Loss Provision", 12, 2),
            (None, None, "Assets"),
            (None, 1, "LIQUID FUNDS", 100, 9),
            (None, None, "b. Bank Balance", 90, 8),
            (None, None, "    1. In Nepal Rastra Bank", 80, 7),
            (None, None, "        Domestic Currency", 80, 7),
            (None, None, "c. Money at Call", 10, 1),
            (None, 4, "LOANS & ADVANCES", 500, 50),
            (None, None, "4.1 LOANS & ADVANCES", 500, 50),
            (None, None, "     a. Private  Sector", 450, 45),
            (None, "TOTAL ASSETS", None, 640, 64),
        ]
        got = {p: v for _, p, v in parse_bankwise(rows, "BS")["AAA"]}
        self.assertEqual(got["Liabilities / Other Liabilities / Loan Loss Provision"], 12)
        self.assertEqual(got["Assets / LIQUID FUNDS / Bank Balance / In Nepal Rastra Bank / Domestic Currency"], 80)
        self.assertEqual(got["Assets / LIQUID FUNDS / Money at Call"], 10)
        self.assertEqual(got["Assets / LOANS & ADVANCES / LOANS & ADVANCES / Private Sector"], 450)
        self.assertEqual(got["Assets / TOTAL ASSETS"], 640)

    def test_pl_dotted_numbering_nests(self):
        from core_analysis.services.nrb_monthly import parse_bankwise
        rows = [
            (None, "BFI Name", "AAA"),
            (None, "Expenses"),
            (None, "7.   Provision for Risk ", 30),
            (None, "     7.1  Loan loss Provision", 30),
            (None, "     7.1.1  General Loan loss Provision", 20),
            (None, "            7.1.1.1 Pass Loan Loss Provision", 5),
            (None, "     7.1.2  Special Loan Loss Provision", 10),
            (None, "12.  Net Profit", 99),
        ]
        got = {p: v for _, p, v in parse_bankwise(rows, "PL")["AAA"]}
        self.assertIn("Expenses / Provision for Risk / Loan loss Provision / "
                      "General Loan loss Provision / Pass Loan Loss Provision", got)
        self.assertEqual(got["Expenses / Provision for Risk / Loan loss Provision / "
                             "Special Loan Loss Provision"], 10)
        self.assertEqual(got["Expenses / Net Profit"], 99)

    def test_monthly_flows_from_ytd(self):
        from core_analysis.services.nrb_monthly import monthly_flows
        s = monthly_flows({"2083-04": {"net_profit_ytd": 70.0},
                           "2083-05": {"net_profit_ytd": 120.0},
                           "2083-03": {"net_profit_ytd": 900.0}})
        self.assertEqual(s["2083-04"]["net_profit_month"], 70.0)   # Shrawan = first month of FY
        self.assertEqual(s["2083-05"]["net_profit_month"], 50.0)

    def test_listing_regex(self):
        from core_analysis.services.nrb_monthly import _ENTRY
        html = ('<a href="https://www.nrb.org.np/bfr/2083-07mid-nov-2026/" target="_blank">'
                '2083-07(Mid Nov, 2026)</a> <a href="https://www.nrb.org.np/contents/uploads/'
                '2026/12/Kartik_2083_Publish.xlsx" class="font-weight-bold">xlsx</a>')
        self.assertEqual(_ENTRY.findall(html), [(
            "2083-07", "Mid Nov, 2026",
            "https://www.nrb.org.np/contents/uploads/2026/12/Kartik_2083_Publish.xlsx")])


class NrbKfiParserTests(TestCase):
    """NRB quarterly Key Financial Indicators PDF table parsing."""

    def test_period_of_quarter_labels(self):
        from core_analysis.services.nrb_kfi import period_of
        self.assertEqual(period_of("2083-84 (Mid October 2026)"), "2083-06")
        self.assertEqual(period_of("2082-83 (Mid-January 2026)"), "2082-09")
        self.assertEqual(period_of("2082-83 (Mid April 2026)"), "2082-12")
        self.assertEqual(period_of("2082-83 (Mid July 2026)"), "2083-03")
        self.assertEqual(period_of("2072-73 (Mid August 2015- Mid July 2016)"), "2073-03")

    def test_numbers_with_layout_spaces(self):
        from core_analysis.services.nrb_kfi import _num
        self.assertEqual(float(_num("3 .38")), 3.38)
        self.assertEqual(float(_num("2 8,902")), 28902)
        self.assertIsNone(_num("-"))

    def test_table_columns_found_by_header_text(self):
        from core_analysis.services.nrb_kfi import _parse_table
        table = [
            ["", "", "Solvency", "", "Liquidity", "Spread * (In %)", "NPL (In %)", "Net NPL (In %)"],
            ["No.", "Code of Bank", "Core Capital", "CAR (In %)", "CD Ratio* (In %)", "", "", ""],
            ["1", "Nepal Bank Limited", "2 8,902", "13.64", "62.14", "3 .38", "4.61", "1.20"],
            ["", "Sub Total", "93,919", "12.45", "57.29", "3.37", "4.37", "1.08"],
            ["Grand Total", "", "628,615", "12.17", "69.89", "3.24", "5.71", "1.25"],
        ]
        rows = _parse_table(table)
        self.assertEqual(len(rows), 1)                     # subtotals dropped
        name, v = rows[0]
        self.assertEqual(name, "Nepal Bank Limited")
        self.assertEqual({k: float(x) for k, x in v.items()}, {
            "core_capital": 28902, "car": 13.64, "cd_ratio": 62.14,
            "spread": 3.38, "npl": 4.61, "net_npl": 1.20})


class DerivedPriceAdjustmentTests(unittest.TestCase):
    """services/price_adjust: bonus/rights factor from NEPSE's previous_close."""

    def test_bonus_ex_date_rescales_earlier_bars(self):
        from core_analysis.services.price_adjust import adjust

        raw = pd.DataFrame({
            "business_date": pd.date_range("2026-08-01", periods=4, freq="D"),
            "open_price": [110.0, 112.0, 100.0, 101.0],
            "high_price": [111.0, 113.0, 102.0, 103.0],
            "low_price": [109.0, 111.0, 99.0, 100.0],
            "close_price": [110.0, 110.0, 101.0, 102.0],
            # ex-date on day 3: NEPSE's previous_close is 110 / 1.10 = 100
            "previous_close": [109.0, 110.0, 100.0, 101.0],
            "total_traded_quantity": [10, 10, 10, 10],
        })
        out = adjust(raw)
        self.assertAlmostEqual(out["close_price_adj"].iloc[1], 100.0)   # 110 * 1/1.1
        self.assertAlmostEqual(out["close_price_adj"].iloc[0], 100.0)
        self.assertAlmostEqual(out["close_price_adj"].iloc[2], 101.0)   # after the event: traded price
        self.assertEqual(out["price_source"].iloc[3], "Traded price")

    def test_small_mismatch_is_a_revision_not_an_event(self):
        from core_analysis.services.price_adjust import adjustment_factors

        raw = pd.DataFrame({
            "close_price": [100.0, 101.0, 102.0],
            "previous_close": [99.0, 99.5, 101.0],   # -1.5%: a close revision
        })
        self.assertTrue((adjustment_factors(raw) == 1.0).all())


class AdjustedPriceTableTests(TestCase):
    """build_adjusted_prices: stored table, events, labels and incremental refresh."""

    def _row(self, i, day, close, prev):
        from datetime import datetime, timezone as tz
        from core_analysis.models import NepseDailyStockPrice
        NepseDailyStockPrice.objects.create(
            api_id=9000 + i, business_date=day, security_id="1", symbol="TSTB", security_name="Test Bank",
            open_price=close, high_price=close, low_price=close, close_price=close,
            previous_close=prev, average_traded_price=close, total_traded_quantity=100,
            total_traded_value=close * 100, total_trades=5, market_capitalization=0,
            fifty_two_week_high=close, fifty_two_week_low=close,
            last_updated_time=datetime(2026, 8, 1, tzinfo=tz.utc))

    def test_build_stores_adjusted_rows_and_labels_bonus(self):
        from datetime import date
        from core_analysis.models import AdjustedPrice, PriceAdjustmentEvent, ProposedDividend
        from core_analysis.services import price_adjust

        self._row(1, date(2026, 8, 3), 110, 108)
        self._row(2, date(2026, 8, 4), 110, 110)
        self._row(3, date(2026, 8, 5), 101, 100)      # 10% bonus ex-date: 110 / 1.1
        ProposedDividend.objects.create(source_id=1, symbol="TSTB", fiscal_year="2082/2083",
                                        bonus_percent=10, cash_percent=5, bookclose_date=date(2026, 8, 4))

        stats = price_adjust.build()
        self.assertEqual(stats["rows_written"], 3)
        rows = {r.business_date: float(r.close_price_adj) for r in AdjustedPrice.objects.all()}
        self.assertAlmostEqual(rows[date(2026, 8, 4)], 100.0)
        self.assertAlmostEqual(rows[date(2026, 8, 5)], 101.0)
        ev = PriceAdjustmentEvent.objects.get()
        self.assertEqual(ev.reason, "Bonus 10%")          # cash is NOT adjusted by NEPSE
        self.assertFalse(ev.flagged)

        # Incremental: a new session with no event only appends; nothing is rebuilt.
        self._row(4, date(2026, 8, 6), 103, 101)
        stats = price_adjust.build()
        self.assertEqual(stats["rewritten"], 0)
        self.assertEqual(AdjustedPrice.objects.count(), 4)
        self.assertAlmostEqual(float(AdjustedPrice.objects.get(business_date=date(2026, 8, 4)).close_price_adj), 100.0)


class QuantStatsTests(unittest.TestCase):
    """Statistics desk maths on made-up prices with known answers."""

    def _prices(self, returns, start="2024-01-01"):
        import numpy as np
        import pandas as pd
        ix = pd.bdate_range(start, periods=len(returns) + 1)
        return pd.Series(100 * np.cumprod(np.r_[1.0, 1.0 + np.asarray(returns)]), index=ix)

    def test_double_index_has_beta_two_and_benchmark_has_none(self):
        import numpy as np
        from core_analysis.services import quant_stats as q
        daily = np.zeros(550)
        daily[4::5] = np.random.default_rng(1).normal(0, 0.01, 110)      # one move a week
        bench, stock = self._prices(daily), self._prices(2 * daily)
        out = q.risk_stats(stock, bench, None, 230)
        self.assertAlmostEqual(out["beta"], 2.0, places=2)
        self.assertAlmostEqual(out["corr"], 1.0, places=2)
        self.assertEqual((out["up_cap"], out["down_cap"]), (200, 200))
        own = q.risk_stats(bench, bench, None, 230)
        self.assertNotIn("beta", own)
        self.assertIn("sharpe", own)

    def test_drawdown_return_and_short_history(self):
        import pandas as pd
        from core_analysis.services import quant_stats as q
        s = pd.Series([100.0, 120, 90, 108],
                      index=pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-05", "2026-01-06"]))
        out = q.risk_stats(s, None, 12, 230)
        self.assertEqual((out["ret"], out["mdd"], out["mdd_date"], out["dd_now"]), (8.0, -25.0, "2026-01-05", -10.0))
        self.assertTrue(out["short"])
        self.assertIsNone(out["cagr"])          # four days must not be annualised
        self.assertNotIn("vol", out)
        self.assertIsNone(q.trailing_returns(s)["1M"])
        self.assertEqual(q.trailing_returns(s)["1D"], 20.0)
        self.assertIsNone(q.trailing_returns(s, pd.Timestamp("2026-01-07"))["1D"])   # no trade in the newest session

    def test_listing_day_placeholder_price_is_dropped(self):
        import pandas as pd
        from core_analysis.services import quant_stats as q
        s = pd.Series([30.0, 330, 340], index=pd.bdate_range("2026-03-26", periods=3))
        self.assertEqual(list(q.clean(s)), [330, 340])

    def test_weekly_pair_spans_the_same_gap_on_both_sides(self):
        import pandas as pd
        from core_analysis.services import quant_stats as q
        ix = pd.to_datetime(["2026-01-02", "2026-01-09", "2026-01-16", "2026-01-23"])
        bench = pd.Series([100.0, 110, 121, 121], index=ix)
        stock = pd.Series([50.0, 60, 60], index=ix[[0, 2, 3]])      # no trade in week 2
        p = q.weekly_pair(stock, bench)
        self.assertAlmostEqual(p["s"].iloc[0], 0.20)
        self.assertAlmostEqual(p["b"].iloc[0], 0.21)

    def test_beta_matches_the_worked_example_in_the_sop(self):
        from unittest.mock import patch
        from core_analysis.services import quant_stats as q
        bench, stock = (self._prices(x) for x in ([.02, -.01, .03, -.02, .01], [.03, -.01, .04, -.03, .02]))
        with patch.dict(q.INTERVALS, {"D": 5}):
            out = q.interval_stats(stock, bench, "D")
        self.assertEqual((out["beta"], out["cov"], out["var_b"], out["pairs"]), (1.4, 0.0006, 0.00043, 5))
        self.assertEqual(out["mean"], 1.0)

    def test_double_index_has_beta_two_at_every_interval(self):
        import numpy as np
        from core_analysis.services import quant_stats as q
        daily = np.zeros(900)
        daily[10::21] = np.random.default_rng(2).normal(0, 0.01, len(daily[10::21]))
        for freq in "DWMB":
            out = q.interval_stats(self._prices(2 * daily), self._prices(daily), freq)
            self.assertAlmostEqual(out["beta"], 2.0, delta=0.03, msg=freq)
            self.assertNotIn("beta", q.interval_stats(self._prices(daily), self._prices(daily), freq))

    def test_months_follow_both_calendars_and_skip_the_one_in_progress(self):
        import pandas as pd
        from core_analysis.services import quant_stats as q
        from core_analysis.services.bs_calendar import to_bs
        self.assertEqual(to_bs("2026-04-14"), (2083, 1, 1))
        self.assertEqual(to_bs("2026-10-18"), (2083, 7, 1))      # Hamro Patro: 1 Kartik 2083
        self.assertIsNone(to_bs("2009-01-01"))
        days = pd.to_datetime(["2026-09-30", "2026-10-16", "2026-10-19", "2026-10-30", "2026-11-13", "2026-11-18"])
        s = pd.Series([1.0, 2, 3, 4, 5, 6], index=days)
        self.assertEqual(list(q.interval_closes(s, "M", days[-1])[1]), [1, 4])      # November not finished
        self.assertEqual(list(q.interval_closes(s, "B", days[-1])[1]), [2, 5])      # Ashwin, Kartik
        # Friday 30 October is the last session of October, so that month counts as finished.
        self.assertEqual(list(q.interval_closes(s[:4], "M", days[3])[1]), [1, 4])


class PriceForecastTests(unittest.TestCase):
    """Forecast tab engine on simulated prices whose true behaviour is known."""

    def _path(self, model, params, days=4000, seed=3):
        import numpy as np
        from core_analysis.services import price_forecast as pf
        r = pf.simulate(model, params, days, 1, np.random.default_rng(seed), 0.0, 6.0)[0]
        return r - r.mean(), np.r_[6.0, 6.0 + np.cumsum(r)]

    def test_fits_recover_known_parameters(self):
        from core_analysis.services import price_forecast as pf
        g = pf.fit_garch(*self._path("garch", {"w": 8e-6, "a": 0.1, "b": 0.85, "nu": 7, "v0": 1.6e-4, "long_run": 1.6e-4}))
        self.assertAlmostEqual(g["a"] + g["b"], 0.95, delta=0.04)
        m = pf.fit_merton(*self._path("merton", {"s": 0.012, "lam": 0.08, "mj": 0.01, "sj": 0.04}))
        self.assertAlmostEqual(m["s"], 0.012, delta=0.001)
        self.assertAlmostEqual(m["lam"], 0.08, delta=0.03)
        o = pf.fit_ou(*self._path("ou", {"a": 0.12, "b": 0.98, "s": 0.02}))
        self.assertAlmostEqual(o["b"], 0.98, delta=0.01)

    def test_gbm_matches_the_textbook_answer_and_repeats(self):
        import math
        import numpy as np
        from core_analysis.services import price_forecast as pf
        px = 100 * np.exp(np.r_[0, np.cumsum(np.random.default_rng(1).normal(0, 0.02, 600))])
        run = lambda: pf.run_models(px, start=100, days=(63,), n=20000, models=("gbm",), target=110, floor=90)[0]["gbm"]
        a, b = run(), run()
        row, s = a["horizons"][63], a["params"]["s"] * math.sqrt(63)
        self.assertEqual(row, b["horizons"][63])
        self.assertAlmostEqual(row["pct"][0], 100 * math.exp(-1.6449 * s), delta=0.8)
        self.assertAlmostEqual(row["pct"][6], 100 * math.exp(1.6449 * s), delta=1.2)
        self.assertAlmostEqual(row["mean"], 100 * math.exp(s * s / 2), delta=0.5)
        self.assertAlmostEqual(row["up"], 0.5, delta=0.015)
        self.assertGreater(row["target"]["touch"], row["target"]["end"])
        self.assertGreaterEqual(row["floor"]["touch"], row["floor"]["end"])

    def test_daily_limit_and_days_without_trades(self):
        import numpy as np
        import pandas as pd
        from core_analysis.services import price_forecast as pf
        r, hit = pf.apply_limit(np.array([[0.5, -0.5, 0.01, 0.0]]), 0.15)
        self.assertEqual(hit, 0.5)
        self.assertAlmostEqual(float(np.expm1(r).max()), 0.15)
        self.assertAlmostEqual(float(np.expm1(r).min()), -0.15)
        days = pd.bdate_range("2026-01-01", periods=5)
        s = pf.align(pd.Series([100.0, 110.0], index=days[[0, 3]]), days)
        self.assertEqual(list(s), [100, 100, 100, 110])                 # carried forward, not past the last trade
        self.assertEqual(pf.log_returns([100, 200, 202])[0], 0.0)        # a break beyond the limit is not a return

    def test_backtest_never_sees_the_future(self):
        import numpy as np
        from core_analysis.services import price_forecast as pf
        px = 100 * np.exp(np.cumsum(np.random.default_rng(5).normal(0, 0.02, 470)))
        days = list(range(470))
        first = min(r[0] for r in pf.backtest(px, days, n=200, horizons=(21,)))
        changed = px.copy()
        changed[first + 1:] *= 1.1                                      # rewrite everything after the first test date
        a, b = ([r[4].tolist() for r in pf.backtest(p, days, n=200, horizons=(21,)) if r[0] == first] for p in (px, changed))
        self.assertEqual(len(a), 7)
        self.assertEqual(a, b)


class QuantDeskPageTests(TestCase):
    def setUp(self):
        from datetime import date, datetime, timedelta, timezone as tz
        from django.core.cache import cache
        from core_analysis.models import AdjustedPrice, CompanyProfile, NepseMarketIndex
        cache.clear()
        CompanyProfile.objects.create(symbol="QTST", security_name="Quant Test Bank", sector_name="Commercial Banks")
        CompanyProfile.objects.create(symbol="QTSTP", security_name="Quant Test Bank Promoter Share",
                                      sector_name="Commercial Banks")
        index_rows, price_rows = [], []
        for i in range(450):
            day = date(2025, 1, 1) + timedelta(days=i)
            if day.weekday() > 4:
                continue
            px = 100 + (i % 11) + i * 0.05
            index_rows.append(NepseMarketIndex(
                api_id=i + 1, business_date=day, sector_name="NEPSE INDEX", open_index=px, high_index=px,
                low_index=px, close_index=px, absolute_change=0, percentage_change=0, turnover_values=0,
                turnover_volume=0, total_transaction=0, number_52_weeks_high=px, number_52_weeks_low=px,
                created_at=datetime(2025, 1, 1, tzinfo=tz.utc)))
            for sym in ("QTST", "QTSTP"):
                price_rows.append(AdjustedPrice(
                    symbol=sym, business_date=day, open_price=px, high_price=px, low_price=px, close_price=px,
                    open_price_adj=px, high_price_adj=px, low_price_adj=px, close_price_adj=px, factor=1, volume=10))
        NepseMarketIndex.objects.bulk_create(index_rows)
        AdjustedPrice.objects.bulk_create(price_rows)

    def test_page_and_apis_are_public(self):
        html = self.client.get("/statistics/").content.decode()
        self.assertIn('id="quantDesk"', html)
        active = html.split('class="mi-nav-link active"', 1)[1].split("</a>", 1)[0]
        self.assertIn("Statistics", active)
        self.assertIn('id="sop-3"', html)

        d = self.client.get("/statistics/api/screen/", {"period": "nonsense"}).json()
        self.assertEqual(d["period"], "1Y")
        self.assertEqual({r["symbol"] for r in d["rows"]}, {"NEPSE INDEX", "QTST"})     # promoter share left out

        p = self.client.get("/statistics/api/profile/", {"symbol": "qtst"}).json()
        self.assertTrue(p["ok"])
        self.assertEqual(len(p["series"]["dates"]), len(p["series"]["bench"]))
        self.assertEqual(sum(b["n"] for b in p["hist"]), p["n"])
        self.assertEqual(self.client.get("/statistics/api/profile/", {"symbol": "NOPE"}).status_code, 404)

        f = self.client.get("/statistics/api/forecast/", {"symbol": "qtst", "target": "130", "floor": "nan", "days": "40", "paths": "9"}).json()
        self.assertEqual((f["n"], f["floor"], f["horizons"]), (10000, None, [21, 40, 63, 126, 252]))
        self.assertEqual(len(f["models"]), 7)
        pct = f["models"]["heston"]["h"]["63"]["pct"]
        self.assertEqual(pct, sorted(pct))
        x = self.client.get("/statistics/api/forecast.xlsx", {"symbol": "QTST"})
        self.assertEqual((x.status_code, x.content[:2]), (200, b"PK"))
        self.assertEqual(self.client.get("/statistics/api/forecast.xlsx", {"symbol": "NOPE"}).status_code, 404)

        c = self.client.get("/statistics/api/correlation/", {"symbols": "QTST,NEPSE INDEX,NOPE"}).json()
        self.assertEqual(c["missing"], ["NOPE"])
        self.assertAlmostEqual(c["matrix"][0][1], 1.0, places=2)

    def test_results_are_read_from_sql_until_the_prices_change(self):
        from unittest.mock import patch
        from django.core.cache import cache
        from core_analysis.models import AdjustedPrice, ComputedResult
        from core_analysis.services import forecast_desk, quant_stats
        screen, forecast = quant_stats.screen("1Y"), forecast_desk.for_symbol("qtst")
        forecast_desk.for_symbol("QTST", target=130.0)                     # a chosen option is not saved
        self.assertEqual(set(ComputedResult.objects.values_list("key", flat=True)), {"screen|1Y", "forecast|QTST"})

        cache.clear()                                                      # as after a server restart
        with patch.object(quant_stats, "load_stocks", side_effect=AssertionError("calculated again")), \
                patch.object(forecast_desk, "build", side_effect=AssertionError("calculated again")):
            self.assertEqual(quant_stats.screen("1Y"), screen)
            self.assertEqual(forecast_desk.for_symbol("QTST"), forecast)

        row = AdjustedPrice.objects.filter(symbol="QTST").latest("business_date")      # a corrected close, same date
        row.delete()
        row.pk, row.close_price_adj = None, row.close_price_adj + 5
        row.save(force_insert=True)
        fresh = next(r for r in quant_stats.screen("1Y")["rows"] if r["symbol"] == "QTST")
        self.assertEqual(fresh["close"], float(row.close_price_adj))
        self.assertEqual(ComputedResult.objects.filter(key="screen|1Y").count(), 1)

    def test_build_command_fills_the_screener_and_drops_old_forecasts(self):
        from io import StringIO
        from unittest.mock import patch
        from django.core.management import call_command
        from core_analysis.models import ComputedResult
        from core_analysis.services import accumulation
        ComputedResult.objects.create(key="forecast|OLD", stamp="x", payload="{}")
        out = StringIO()
        from core_analysis.services import intrinsic_value
        # the raw floor sheet and statement tables are not in the test database
        with patch.object(accumulation, "SAVED_RANGES", ()), patch.object(intrinsic_value, "saved_stamp", return_value="s"), \
                patch.object(intrinsic_value, "inputs", return_value={"ok": True}) as inputs:
            call_command("build_saved_results", stdout=out)
        inputs.assert_called_once_with()
        self.assertEqual(set(ComputedResult.objects.values_list("key", flat=True)),
                         {"screen|1Y", "screen|2Y", "screen|3Y", "screen|ALL"})
        self.assertIn("1 old forecast(s) removed", out.getvalue())


class NrbRatesTests(TestCase):
    """NRB Data (NEPSE Data): parsing, storing and the report."""

    def test_parsing_and_classifying(self):
        from core_analysis.services import nrb_rates as n
        page = ('<input type="hidden" name="rate_type" value="SHORT_TERM_RATE"/><select name="rate_id">'
                '<option value="59">91 Days</option><option value="160">40 days</option></select>')
        self.assertEqual(n.parse_options(page), ("SHORT_TERM_RATE", [(59, "91 Days"), (160, "40 days")]))
        self.assertEqual(n.classify(59, "91 Days")[:2], ("tbill", "91 Days"))
        self.assertEqual(n.classify(160, "40 days")[:2], ("auction", "40 Days"))       # a tenor we have not seen
        self.assertEqual(n.classify(999, "New kind of rate")[:2], ("other", "New kind of rate"))
        got = n.parse_values({"label": ["April 13, 2023"] * 3 + ["January 1, 1970"], "values": [6.4953, 6.0988, 6.4953, 0]})
        self.assertEqual(got, {date(2023, 4, 13): [6.0988, 6.4953]})                   # repeats once, current one last

    def test_store_and_report(self):
        from django.core.cache import cache
        from core_analysis.models import NrbRate, NrbRateValue
        from core_analysis.services import nrb_rates as n
        cache.clear()
        bill = NrbRate.objects.create(rate_id=59, rate_type="SHORT_TERM_RATE", section="tbill", name="91 Days")
        d = [date(2026, 9, i) for i in (1, 8, 15, 22)]
        self.assertEqual(n.store(bill, {d[0]: [2.0], d[1]: [0.0], d[2]: [1.4, 1.3461], d[3]: [1.0093]}), 4)
        self.assertEqual(n.store(bill, {d[2]: [1.4, 1.3461], d[3]: [1.0093]}), 0)      # nothing new
        self.assertEqual(n.store(bill, {d[3]: [1.01]}), 1)                             # corrected by NRB
        self.assertEqual(NrbRateValue.objects.count(), 5)                              # older dates are kept

        api = reverse("nepse_data_api", args=["nrb-rates"])
        newest = self.client.get(api).json()
        self.assertEqual([(r["date"], r["value"], r["prev"], r["change"]) for r in newest["rows"]],
                         [("2026-09-22", 1.01, 1.3461, -0.3361)])
        history = self.client.get(api, {"rate": "r-59"}).json()
        self.assertEqual([r["value"] for r in history["rows"]], [1.01, 1.3461, 1.4, 2.0])     # 0 left out
        self.assertEqual(history["meta"]["chart"]["lines"][0]["data"],
                         [["2026-09-01", 2.0], ["2026-09-15", 1.3461], ["2026-09-22", 1.01]])
        self.assertEqual(len(self.client.get(api, {"rate": "s-tbill", "start": "2026-09-16"}).json()["rows"]), 1)
        self.assertEqual(self.client.get(api, {"rate": "r-1"}).json()["rows"], [])
        policy = NrbRate.objects.create(rate_id=99, rate_type="POLICY_RATE", section="corridor", name="Policy rate")
        n.store(policy, {date(2025, 7, 17): [4.5], date(2025, 12, 2): [4.25]})
        line = self.client.get(api, {"rate": "r-99", "start": "2025-09-01", "end": "2026-01-01"}).json()["meta"]["chart"]["lines"][0]
        self.assertEqual(line["data"], [["2025-09-01", 4.5], ["2025-12-02", 4.25], ["2026-01-01", 4.25]])  # stays in force
        with patch("core_analysis.services.nepse_reports.latest_floorsheet_date", return_value=None):   # table not in the test DB
            html = self.client.get(reverse("nepse_data_report", args=["nrb-rates"])).content.decode()
        self.assertIn('<option value="r-59">91 Days</option>', html)
        csv = self.client.get(reverse("nepse_data_export", args=["nrb-rates"]), {"rate": "r-59"})
        self.assertEqual(len(b"".join(csv.streaming_content).decode("utf-8-sig").splitlines()), 5)


class KalashFundamentalsTests(TestCase):
    """Kalash Stock statements: stored as published, mapped by value, refused when unsound."""

    @staticmethod
    def _period(fy, q, **values):
        return {"fiscalYearAD": fy, "quarterNo": f"Q{q}", "items": [
            {"itemName": n.replace("_", " "), "itemType": "mapped", "itemLevel": 1, "isBold": False,
             "itemValue": v} for n, v in values.items()]}

    def test_double_encoded_reply_is_stored_once_per_quarter(self):
        import json as _json
        from core_analysis.models import KalashStatement
        from core_analysis.services import kalash_fundamentals as kf

        reply = _json.dumps({"result": _json.dumps([self._period("2026/2027", 1, Total_Assets=100.0)])})
        self.assertEqual(kf.store("AAA", "BS", kf.decode(reply)), 1)
        self.assertEqual(kf.store("AAA", "BS", kf.decode(reply)), 0)      # unchanged: no rewrite
        row = KalashStatement.objects.get()
        self.assertEqual((row.fiscal_year_ad, row.quarter), ("2026/27", 1))
        self.assertEqual(_json.loads(row.items)[0]["name"], "Total Assets")

    def test_lines_are_tied_to_our_codes_by_matching_figures(self):
        from core_analysis.services import kalash_fundamentals as kf

        stmts, ours = [], {}
        for n, q in enumerate((1, 2, 3, 4)):
            items = [{"name": "Cash & Cash Equivalent", "level": 1, "value": 10.0 + n},
                     {"name": "Odd Line", "level": 1, "value": 99.0 + n}]
            stmts.append(("AAA", "BS", "2025/26", q, items))
            ours[("AAA", "2025/26", q, "BS")] = {"x_cash": 10.0 + n, "x_other": 7.0}
        with patch.object(kf, "_statements", return_value=stmts), \
                patch.object(kf, "_ours", return_value=ours), \
                patch.object(kf, "_sectors", return_value={"AAA": "Banks"}):
            mapping = kf.learn_mapping(save=False)
        self.assertEqual(mapping, {"Banks": {"BS": {"1|Cash & Cash Equivalent": "x_cash"}}})

    def test_unsound_statements_and_figures_are_refused(self):
        from core_analysis.services import kalash_fundamentals as kf

        line = lambda name, v: {"name": name, "level": 1, "value": v}
        q3 = [line("Interest Income", 300.0), line("Fee Income", 60.0), line("Other", 30.0)]
        # A Q4 that copies Q3, and a Q4 below its year-to-date Q3.
        self.assertEqual(kf.statement_problem("IS", q3, q3), "same figures as the quarter before")
        lower = [line("Interest Income", 100.0), line("Fee Income", 20.0), line("Other", 10.0)]
        self.assertIn("year-to-date", kf.statement_problem("IS", lower, q3))
        self.assertEqual(kf.statement_problem("IS", lower, q3, same_year=False), "")
        unbalanced = [line("Total Assets", 100.0), line("Total Liabilities & Equity", 120.0)]
        self.assertEqual(kf.statement_problem("BS", unbalanced), "balance sheet does not balance")
        # Single figures: 0 or 10x away from ours keeps ours; a gap in ours is filled.
        self.assertEqual(kf._figure_problem(0.0, 50.0), "Kalash shows 0")
        self.assertTrue(kf._figure_problem(5000.0, 50.0))
        self.assertEqual(kf._figure_problem(55.0, 50.0), "")
        self.assertEqual(kf._figure_problem(55.0, 0.0), "")
        # Same net profit on both sides: a differing line is a grouping difference.
        items = [line("Other Income", 5.0), line("Net Profit", 40.0)]
        lines = {"1|Other Income": "x_is_450_other", "1|Net Profit": "x_is_490_net_profit"}
        self.assertTrue(kf._anchor_agrees("IS", items, lines, {"x_is_490_net_profit": 40.0}))
        self.assertFalse(kf._anchor_agrees("IS", items, lines, {"x_is_490_net_profit": 31.0}))

    def test_far_figure_wins_when_ours_is_the_odd_one_out(self):
        from core_analysis.services import kalash_fundamentals as kf
        # NICA 2025/26 Q4: ours 23.9m between 386bn quarters, Kalash 388bn.
        self.assertTrue(kf._fits_neighbours(388e6, 23.9e3, [386e6, 389e6]))
        self.assertFalse(kf._fits_neighbours(23.9e3, 388e6, [386e6, 389e6]))
        self.assertFalse(kf._fits_neighbours(388e6, 23.9e3, [None, 0]))


class NonEquitySymbolTests(TestCase):
    def test_fund_listed_under_a_bank_sector_is_not_a_stock(self):
        from django.core.cache import cache

        from core_analysis.models import CompanyProfile, ListedShares
        from core_analysis.services.accumulation import _non_equity_symbols
        for sym, name, kind in (("LSH12", "LS Horizon 12", "CDS"), ("LSL", "Laxmi Sunrise Bank Limited", "EQ"),
                                ("NEWCO", "Newly Listed Limited", "")):
            CompanyProfile.objects.create(symbol=sym, security_name=name, sector_name="Commercial Banks")
            ListedShares.objects.create(symbol=sym, instrument=kind, listed_shares=1000)
        cache.clear()
        self.addCleanup(cache.clear)
        self.assertEqual(_non_equity_symbols(), {"LSH12"})


class OrderFlowTests(SimpleTestCase):
    """Order Flow board: bars, smart-money structure, trade plan and the API."""

    def test_trades_become_bars_from_eleven_with_pre_open_in_the_first(self):
        from core_analysis.services import order_flow as of
        rows = [(10 * 60 + 46, 10, 100.0), (11 * 60 + 5, 5, 102.0), (11 * 60 + 20, 7, 99.0), (11 * 60 + 29, 1, 101.0)]
        self.assertEqual(of.bars(rows, 15), [[0, 100.0, 102.0, 100.0, 102.0, 15], [1, 99.0, 101.0, 99.0, 101.0, 8]])

    def test_break_above_a_swing_high_is_bos_with_the_last_down_candle_as_order_block(self):
        from core_analysis.services import order_flow as of
        # [i, open, high, low, close, vol]: rise to a swing high (12), pull back, break it.
        closes = [10, 11, 12, 11, 10.5, 10.2, 11, 12.5, 13]
        bs, prev = [], 10
        for i, c in enumerate(closes):
            bs.append([i, prev, max(prev, c) + 0.1, min(prev, c) - 0.1, c, 100])
            prev = c
        st = of.structure(bs)
        kinds = [(e["kind"], e["dir"]) for e in st["events"]]
        self.assertIn(("BOS", 1), kinds)
        self.assertEqual(st["ob"]["dir"], 1)
        self.assertLess(bs[st["ob"]["i"]][4], bs[st["ob"]["i"]][1])      # a down candle

    def test_support_and_resistance_are_turning_points_a_days_move_away(self):
        from core_analysis.services import order_flow as of
        path = [100, 104, 108, 112, 116, 120, 116, 112, 108, 104, 100, 96, 92, 90, 92, 96, 100, 104, 106, 104, 102, 100, 102, 103]
        daily = [(p + 1.0, p - 1.0, float(p)) for p in path]
        lv = of.support_resistance(daily, 103.0)
        self.assertEqual((lv["S1"], lv["R1"], lv["R2"]), (89.0, 107.0, 121.0))
        self.assertEqual(lv["est"], ["S2"])                       # nothing traded below 89
        self.assertLess(lv["S2"], 89.0)
        top = of.support_resistance(daily, 130.0)                 # above everything: resistance can only be estimated
        self.assertEqual(top["est"], ["R1", "R2"])
        self.assertEqual(top["S1"], 121.0)
        self.assertIsNone(of.support_resistance(daily[:5], 103.0))

    def test_trade_plan_stops_below_the_zone_and_targets_the_next_levels(self):
        from core_analysis.services import order_flow as of
        piv = {"S2": 95.0, "S1": 100.0, "R1": 110.0, "R2": 115.0, "est": []}
        plan = of.trade_plan(1, 106.0, (104.0, 105.0), piv)
        self.assertAlmostEqual(plan["stop"], 103.79, places=2)
        self.assertEqual(plan["targets"], [110.0, 115.0])
        self.assertEqual(plan["rr"], round((110 - 106) / (106 - 103.792), 1))
        self.assertEqual(of.trade_plan(-1, 106.0, (107.0, 108.0), piv)["targets"], [100.0, 95.0])

    def test_api_returns_the_board_and_a_stock(self):
        from core_analysis.services import order_flow as of
        with patch.object(of, "board", return_value={"ok": True, "tf": 30}) as b:
            r = self.client.get(reverse("order_flow_api"), {"tf": "30"})
        self.assertEqual(r.json(), {"ok": True, "tf": 30})
        self.assertEqual(b.call_args.kwargs["tf"], 30)
        with patch.object(of, "detail", return_value=None):
            r = self.client.get(reverse("order_flow_stock_api"), {"symbol": "NOPE", "date": "2026-12-21"})
        self.assertEqual(r.status_code, 404)


class ProposedDividendPageTests(TestCase):
    """/dividends/: par per instrument, cash yield at the latest close, book-close status."""

    def _price(self, n, sym, close, day):
        from django.utils import timezone as djtz
        from core_analysis.models import NepseDailyStockPrice
        NepseDailyStockPrice.objects.create(
            api_id=n, business_date=day, security_id=sym, symbol=sym, security_name=sym,
            open_price=close, high_price=close, low_price=close, close_price=close, previous_close=close,
            average_traded_price=close, total_traded_quantity=1, total_traded_value=close, total_trades=1,
            market_capitalization=0, fifty_two_week_high=close, fifty_two_week_low=close,
            last_updated_time=djtz.now())

    def _div(self, n, sym, bonus, cash, **kw):
        from core_analysis.models import ProposedDividend
        return ProposedDividend.objects.create(
            source_id=n, symbol=sym, company_name=sym, fiscal_year="2082/2083",
            bonus_percent=bonus, cash_percent=cash, total_percent=(bonus or 0) + (cash or 0),
            announcement_date=date(2026, 12, 20), **kw)

    def test_rows_use_par_and_latest_close(self):
        from core_analysis.dividend_views import dividend_rows
        from core_analysis.models import CompanyProfile
        CompanyProfile.objects.create(symbol="FUND1", security_name="Fund", sector_name="Mutual Fund")
        CompanyProfile.objects.create(symbol="BANKA", security_name="Bank", sector_name="Commercial Banks")
        today = date(2026, 12, 23)
        self._price(1, "BANKA", Decimal("400"), today)
        self._price(2, "FUND1", Decimal("10"), today)
        self._price(3, "HATHY", Decimal("500"), today)
        self._div(1, "BANKA", Decimal("10"), Decimal("20"), bookclose_date=today + timedelta(days=3))
        self._div(2, "FUND1", None, Decimal("10"), bookclose_date=today + timedelta(days=20))
        self._div(3, "HATHY", None, Decimal("10"), bookclose_date=today - timedelta(days=1))
        self._div(4, "GONE", None, Decimal("5"))
        rows = {r["symbol"]: r for r in dividend_rows(today=today)[0]}

        bank = rows["BANKA"]                       # Rs 100 par: 20% cash = Rs 20 on Rs 400
        self.assertEqual((bank["cash_rs"], bank["cash_yield"]), (20.0, 5.0))
        self.assertEqual(bank["ex_bonus"], round(400 / 1.1, 2))
        self.assertEqual((bank["kind"], bank["status"], bank["days"]), ("both", "soon", 3))
        fund = rows["FUND1"]                       # units are Rs 10: 10% = Re 1 on Rs 10
        self.assertEqual((fund["par"], fund["cash_yield"], fund["status"]), (10.0, 10.0, "upcoming"))
        self.assertEqual((rows["HATHY"]["par"], rows["HATHY"]["cash_yield"], rows["HATHY"]["status"]),
                         (50.0, 1.0, "closed"))
        gone = rows["GONE"]                        # no price, no book-close date
        self.assertEqual((gone["price"], gone["cash_yield"], gone["status"]), (None, None, "awaiting"))

    def test_page_renders(self):
        self._div(1, "BANKA", Decimal("10"), Decimal("20"))
        r = self.client.get(reverse("proposed_dividends"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'id="dvData"')
        self.assertContains(r, "2082/2083")

    def test_one_company_keeps_every_year(self):
        """ShareSansar's id is the company's: a second year must not replace the first."""
        from core_analysis.dividend_views import dividend_rows
        from core_analysis.models import ProposedDividend
        today = date(2026, 12, 23)
        self._price(1, "BANKA", Decimal("400"), today)
        for fy in ("2082/2083", "2081/2082", "2080/2081"):
            ProposedDividend.objects.create(source_id=7, symbol="BANKA", company_name="Bank",
                                            fiscal_year=fy, cash_percent=10, total_percent=10)
        for n in range(11, 17):                    # a busy newest year must not crowd out the older ones
            self._div(n, f"CO{n}", None, Decimal("5"), bookclose_date=today - timedelta(days=n))
        rows = {r["fy"]: r for r in dividend_rows(today=today)[0] if r["symbol"] == "BANKA"}
        self.assertEqual(len(rows), 3)
        self.assertEqual((rows["2081/2082"]["status"], rows["2081/2082"]["cash_yield"]), ("awaiting", 2.5))
        old = rows["2080/2081"]                    # long settled: no yield on today's price
        self.assertEqual((old["status"], old["cash_yield"]), ("closed", None))


class BankForecastTests(TestCase):
    """The walk-forward test must only use what was known, and score quarters alone."""

    def _data(self):
        """One bank: loans 1,000, NII 10 a month, costs 6 and provision 3 a quarter."""
        from core_analysis.services import bank_forecast as b
        pub, nrb = {}, {}
        for t in range(b.quarter_no(2078, 1), b.quarter_no(2083, 1) + 1):
            q = b.split(t)[1]
            pub[("NABIL", t)] = {"nii": 30.0 * q, "op": 21.0 * q, "provision": 3.0 * q, "profit": 13.65 * q}
        for y in range(2080, 2084):
            for m in range(1, 13):
                k = (m - 4) % 12 + 1                       # months into the fiscal year
                nrb[("NABIL", f"{y}-{m:02d}")] = {"ii": 25.0 * k, "ie": 15.0 * k, "loans": 1000.0, "np": 4.55 * k, "nl": 0}
        return b, pub, nrb

    def test_steady_bank_is_forecast_exactly_at_every_stage(self):
        b, pub, nrb = self._data()
        fc = b.Forecaster(pub, nrb)
        t = b.quarter_no(2082, 2)
        self.assertEqual(b.months(t), ["2082-07", "2082-08", "2082-09"])
        self.assertEqual(b.months(b.quarter_no(2082, 4)), ["2083-01", "2083-02", "2083-03"])
        self.assertEqual(fc.actual("NABIL", t, "nii"), 30.0)     # the quarter alone, not 60 to date
        for n in b.STAGES:
            f = fc.forecast("NABIL", t, n)
            self.assertAlmostEqual(f["nii"], 30.0)
            self.assertAlmostEqual(f["provision"], 3.0)
            self.assertAlmostEqual(f["profit"], 0.65 * 21)

    def test_no_look_ahead(self):
        b, pub, nrb = self._data()
        t = b.quarter_no(2082, 2)
        want = [b.Forecaster(pub, nrb).forecast("NABIL", t, n) for n in b.STAGES]
        for k in list(pub):
            if k[1] >= t:
                pub[k] = {x: 1e6 for x in pub[k]}
        for n in b.STAGES:                                    # wipe every month not yet out
            cut = {k: v for k, v in nrb.items() if k[1] <= f"2082-{6 + n:02d}"}
            self.assertEqual(b.Forecaster(pub, cut).forecast("NABIL", t, n), want[n])

    def test_score_and_verdict(self):
        b, pub, nrb = self._data()
        s = b.score([(110, 100), (45, 50), (None, 7)])
        self.assertEqual((s["n"], s["in10"]), (2, 100.0))
        self.assertAlmostEqual(s["miss"], 10.0)
        d = b.accuracy_test((pub, nrb, {}, {}))
        self.assertEqual((d["early"], d["late"]), (["2081/82 Q1", "2081/82 Q4"], ["2082/83 Q1", "2083/84 Q1"]))
        self.assertEqual(d["nrb_match"][0], d["nrb_match"][1])
        self.assertFalse(b._gains({"own": {"miss": 9.5}, "last": {"miss": 10}, "avg4": {"miss": 12}}))
        self.assertTrue(b._gains({"own": {"miss": 8.9}, "last": {"miss": 10}, "avg4": {"miss": 12}}))

    def test_next_quarter(self):
        b, pub, nrb = self._data()
        for k in [k for k in nrb if k[1] > "2083-07"]:
            del nrb[k]
        x = b.next_quarter(b.Forecaster(pub, nrb))
        self.assertEqual((x["label"], x["months_in"]), ("2083/84 Q2", 1))
        r = x["rows"][0]
        self.assertAlmostEqual(r["nii"], 30.0)
        self.assertAlmostEqual(r["low"], 13.65)                # never missed, so no range
        self.assertAlmostEqual(r["ytd_high"], 27.3)            # published Q1 + this quarter
        self.assertEqual(x["held"][0], x["held"][1])
        # Once NRB's quarter-end month is in, its own profit replaces the range.
        for m, k in (("08", 5), ("09", 6)):
            nrb[("NABIL", f"2083-{m}")] = {"ii": 25.0 * k, "ie": 15.0 * k, "loans": 1000.0, "np": 5.0 * k, "nl": 0}
        x = b.next_quarter(b.Forecaster(pub, nrb))
        self.assertEqual(x["months_in"], 3)
        self.assertAlmostEqual(x["rows"][0]["high"], 30.0 - 13.65)

    def test_statement_lines_add_up(self):
        b, pub, nrb = self._data()
        for (s, t), f in pub.items():                         # 30 nii + 8 income - 14 costs = 24
            q = b.split(t)[1]
            f.update({k: v * q for k, v in dict(
                ii=75.0, ie=45.0, fee_in=6.0, fee_out=1.0, trading=2.0, other_in=1.0, income=38.0, staff=8.0,
                office=4.0, depreciation=2.0, nonop_in=1.0, nonop_out=0.5, pbt=21.5, distributable=9.0).items()})
        for k in [k for k in nrb if k[1] > "2083-07"]:
            del nrb[k]
        d = b.statement("NABIL", (pub, nrb, {}, {}))
        r = {x["key"]: x for x in d["rows"]}
        v = {k: x["value"] for k, x in r.items()}
        self.assertAlmostEqual(v["ii"] - v["ie"], v["nii"])
        self.assertAlmostEqual(v["nii"] + v["fee_in"] - v["fee_out"] + v["trading"] + v["other_in"], v["income"])
        self.assertAlmostEqual(v["income"] - v["staff"] - v["office"] - v["depreciation"], v["ppop"])
        self.assertAlmostEqual(v["ppop"] - v["provision"], v["op"])
        self.assertAlmostEqual(v["op"] + v["nonop_in"] - v["nonop_out"] - v["tax"], v["profit"])
        self.assertAlmostEqual(r["income"]["ytd"], 76.0)
        self.assertEqual((v["distributable"], r["distributable"]["last_year"]), (None, 9.0))
        self.assertFalse(b.statement("NLIC", (pub, nrb, {}, {}))["ok"])
        self.assertFalse(self.client.get(reverse("nrb_forecast_statement_api"), {"symbol": "NLIC"}).json()["ok"])

    def test_latest_nrb_month_is_laid_out_as_the_statement(self):
        b, pub, nrb = self._data()
        for p in ("2083-06", "2083-07"):
            k = {"2083-06": 3, "2083-07": 4}[p]
            nrb[("NABIL", p)] = {n: v * k for n, v in dict(
                ii=25.0, ie=15.0, commission=3.0, commission_out=1.0, fx_deal=1.0, other_op=0.5, non_op=0.5, staff=2.0,
                bonus=1.0, office=2.0, risk=4.0, write_back=3.0, recovery=0.5, written_off=0.5, tax=2.0, np=6.0).items()}
            nrb[("NABIL", p)].update(loans=1000.0, nl=0)
        for k in [k for k in nrb if k[1] > "2083-07"]:
            del nrb[k]
        fc = b.Forecaster(pub, nrb)
        fc.pub[("NABIL", b.quarter_no(2083, 1))].update(fee_in=9.0, trading=60.0)
        m = b.latest_month(fc, "NABIL")
        self.assertEqual(m["period"], "2083-07")
        self.assertAlmostEqual(m["lines"]["ii"], 25.0)            # Kartik alone, not four months
        self.assertAlmostEqual(m["lines"]["staff"], 3.0)          # bonus is a staff cost in the reports
        self.assertAlmostEqual(m["lines"]["provision"], 1.0)
        self.assertAlmostEqual(m["lines"]["profit"], 6.0)         # ends at NRB's own net profit
        self.assertIn("trading", m["rough"])
        self.assertNotIn("fee_in", m["rough"])
        row = {r["key"]: r for r in b.statement("NABIL", (pub, nrb, {}, {}))["rows"]}
        self.assertAlmostEqual(row["nii"]["month"], 10.0)
        self.assertIsNone(row["depreciation"]["month"])

    def test_profit_range_follows_the_banks_own_misses(self):
        from core_analysis.services import bank_forecast as b
        steady = [("NABIL", t, 0.01 * (-1) ** t) for t in range(20)]
        wild = [("NICA", t, 0.5 * (-1) ** t) for t in range(20)]
        r = b.profit_ranges(steady + wild)
        self.assertLess(r["NABIL"][1], r["NICA"][1])
        self.assertLess(r["NICA"][0], 0)

    def test_api_without_data(self):
        with patch("core_analysis.services.bank_forecast.load", return_value=({}, {}, {}, {})):
            self.assertFalse(self.client.get(reverse("nrb_forecast_test_api")).json()["ok"])


class BankYearTests(TestCase):
    """Full-year projection: a steady bank repeats itself, and the lines add up."""

    def _data(self, last_month=4):
        from core_analysis.services import bank_forecast as b
        flow = dict(ii=75.0, ie=45.0, nii=30.0, fee_in=6.0, fee_out=1.0, trading=2.0, other_in=1.0, income=38.0, staff=8.0,
                    office=4.0, depreciation=2.0, provision=3.0, op=21.0, nonop_in=1.0, nonop_out=1.0, pbt=21.0, profit=14.7)
        pub = {("NABIL", t): {**{k: v * b.split(t)[1] for k, v in flow.items()}, "paid_up": 1000.0}
               for t in range(b.quarter_no(2078, 1), b.quarter_no(2083, 1) + 1)}
        nrb = {}
        for y in range(2080, 2084):
            for m in range(1, 13):
                k = (m - 4) % 12 + 1
                nrb[("NABIL", f"{y}-{m:02d}")] = dict(ii=25.0 * k, ie=15.0 * k, commission=2.0 * k, commission_out=k / 3, staff=8 * k / 3,
                                                      office=2.0 * k, np=4.9 * k, nl=0, loans=4000.0, deposits=5000.0)
        end = f"2083-{3 + last_month:02d}"
        return pub, {k: v for k, v in nrb.items() if k[1] <= end}

    def test_steady_bank_repeats_last_year(self):
        from core_analysis.services import bank_year as y
        pub, nrb = self._data()
        d = y.full_year({"NABIL": 588.0}, (pub, nrb, {}, {}), {})
        self.assertEqual((d["fy"], d["q"], d["months"], d["month"]), ("2083/84", 1, 4, "2083-07"))
        b = d["banks"][0]
        v = {r["key"]: r for r in b["lines"]}
        self.assertAlmostEqual(v["nii"]["booked"], 40.0)          # the Q1 report carried on to Kartik
        self.assertAlmostEqual(v["nii"]["same"], 40.0)
        self.assertEqual((v["nii"]["months"], v["trading"]["months"]), (4, 3))
        for key, want in (("ii", 300), ("ie", 180), ("nii", 120), ("fee_in", 24), ("staff", 32), ("trading", 8)):
            self.assertAlmostEqual(v[key]["total"], want)
        self.assertAlmostEqual(v["provision"]["total"], 3 + 9 * y.CHARGE_CUT)
        t = {k: r["total"] for k, r in v.items()}
        self.assertAlmostEqual(t["income"] - t["staff"] - t["office"] - t["depreciation"] - t["provision"]
                               + t["nonop_in"] - t["nonop_out"] - t["tax"], t["profit"])
        self.assertAlmostEqual(b["best"], (t["profit"] + 58.8) / 2)
        self.assertAlmostEqual(b["pe"], 588 / (b["best"] / 10))
        for f in pub.values():                                     # a fifth of paid-up is preference shares
            f["shares"] = 8.0
        b = y.full_year({}, (pub, nrb, {}, {}), {})["banks"][0]
        self.assertAlmostEqual(b["eps"], b["best"] / 8)
        self.assertEqual([r["fy"] for r in b["track"]], ["2082/83", "2081/82", "2080/81"])

    def test_unusual_tax_rate_is_not_carried_on(self):
        from core_analysis.services.bank_year import tax_rate
        f = lambda pbt, tax: {"pbt": pbt, "tax": tax}
        self.assertAlmostEqual(tax_rate(f(100, 31), f(100, 37))[0], 0.31)
        self.assertAlmostEqual(tax_rate(f(100, 16), f(100, 37))[0], 0.37)       # NBL: far below its usual rate
        self.assertAlmostEqual(tax_rate(f(100, 48), f(100, 115))[0], 0.30)      # Prabhu: both unusable
        self.assertAlmostEqual(tax_rate(f(-5, 1), f(-9, 2))[0], 0.30)

    def test_eps_after_preference_dividend_and_new_shares(self):
        from core_analysis.services import bank_forecast as b, bank_year as y
        pub, nrb = self._data()
        for (s, t), f in pub.items():
            f.update(shares=8.0, eps=(58.8 - 4.0) / 8 / 1000)                  # the reports leave out Rs 4 mn a year
        d = y.full_year({}, (pub, nrb, {}, {}), {}, {})["banks"][0]
        self.assertAlmostEqual(d["pref"], 4.0)
        self.assertAlmostEqual(d["eps"], (d["best"] - 4) / 8)
        self.assertAlmostEqual(d["eps_last"], 54.8 / 8)
        self.assertFalse(d["issued"])
        d = y.full_year({}, (pub, nrb, {}, {}), {}, {"NABIL": 12_000_000})["banks"][0]
        self.assertTrue(d["issued"])
        self.assertAlmostEqual(d["eps"], (d["best"] - 4) / 12)
        pub[("NABIL", b.quarter_no(2083, 1))]["eps"] = 58.8 / 8 / 1000          # only one report shows a gap: ignore it
        self.assertEqual(y.full_year({}, (pub, nrb, {}, {}), {}, {})["banks"][0]["pref"], 0)

    def test_rates_move_interest_and_growth_moves_loans(self):
        from core_analysis.services import bank_forecast as b, bank_year as y
        pub, nrb = self._data()
        rates = {("NABIL", f"2083-{m:02d}"): {"spread": 3.0, "base_rate": 5.0} for m in range(4, 8)}
        flat = y.Year(b.Forecaster(pub, nrb), rates).project("NABIL", 2083, 1, 4)["total"]["nii"]
        rates[("NABIL", "2083-08")] = {"spread": 2.7, "base_rate": 5.0}
        self.assertLess(y.Year(b.Forecaster(pub, nrb), rates).project("NABIL", 2083, 1, 4)["total"]["nii"], flat)
        rates[("NABIL", "2083-09")] = {"spread": 9.0, "base_rate": 5.0}     # not out yet: must not be used
        self.assertLess(y.Year(b.Forecaster(pub, nrb), rates).project("NABIL", 2083, 1, 4)["total"]["nii"], flat)
        nrb[("NABIL", "2082-07")]["loans"] = 3600.0
        fc = b.Forecaster(pub, nrb)
        self.assertAlmostEqual(fc.loan_growth("NABIL", "2083-07"), 4000 / 3600 - 1)
        self.assertGreater(fc.loans("NABIL", b.quarter_no(2083, 2), 1), 4000)

    def test_report_ahead_of_nrb_and_api(self):
        from core_analysis.services import bank_year as y
        pub, nrb = self._data(last_month=2)                        # Q1 is published, NRB's Ashwin file is not
        self.assertTrue(y.full_year({}, (pub, nrb, {}, {}), {})["ok"])
        with patch("core_analysis.services.bank_forecast.load", return_value=({}, {}, {}, {})):
            self.assertFalse(self.client.get(reverse("nrb_full_year_api")).json()["ok"])


class ExpectedDividendTests(TestCase):
    """Capacity, the two estimates and the copied-lines guard."""

    def _fig(self, dist, retained, stat=100.0, reg=10.0):
        return {"distributable": dist, "retained": retained, "paid_up": 1000.0,
                "statutory": stat, "regulatory": reg, "profit": dist + stat + reg}

    def _figs(self):
        return {
            ("NABIL", 2082, 4): self._fig(200.0, 160.0, 41),      # retained earnings bind: 16%
            ("NABIL", 2083, 1): self._fig(30.0, 500.0, 42),       # 3% a quarter: 12% a year
            ("PRVU", 2082, 4): self._fig(-50.0, -20.0, 43),
            ("NBL", 2082, 4): self._fig(120.0, 300.0, 44),
            ("EBL", 2082, 4): self._fig(900.0, 100.0, 50, 5),     # same transfers as HBL: copied
            ("HBL", 2082, 4): self._fig(5.0, 80.0, 50, 5),
        }

    def _report(self):
        from core_analysis.services import expected_dividend as e
        return e.report(self._figs(), {("NABIL", 2081): (0.0, 8.0), ("NABIL", 2082): (5.0, 7.0),
                                       ("NBL", 2078): (0.0, 6.0)},
                        {"NABIL": (12.5, "2083-03"), "HBL": (10.5, "2083-03")}, {"NABIL": 500.0})

    def test_estimates(self):
        d = self._report()
        rows = {r["symbol"]: r for r in d["rows"]}
        n = rows["NABIL"]
        self.assertAlmostEqual(n["capacity"], 16.0)
        self.assertAlmostEqual(n["estimate"], 0.75 * 16 + 0.25 * 8)
        self.assertEqual((n["declared"], n["gap"]), (12.0, -2.0))
        self.assertAlmostEqual(n["next"], 0.5 * 12 + 0.5 * 12)    # Q1 pace and the declared 12%
        self.assertAlmostEqual(n["next_yield"], 2.4)
        self.assertEqual((rows["PRVU"]["estimate"], rows["PRVU"]["nil"]), (0.0, True))
        self.assertIn("since 2078/79", rows["NBL"]["notes"][0])
        self.assertEqual((d["fy"], d["next_fy"], d["next_q"]), ("2082/83", "2083/84", 1))

    def test_capacity_is_on_ordinary_shares(self):
        from core_analysis.services import expected_dividend as e
        figs = {("NABIL", 2082, 3): {**self._fig(90.0, 160.0, 41), "shares": 8.0},       # Rs 200 of 1,000 is preference
                ("NABIL", 2082, 4): {**self._fig(200.0, 160.0, 42), "shares": 10.0},     # year-end counted them all
                ("SCB", 2082, 4): self._fig(200.0, 160.0, 43)}                           # no count filed
        m = e.Model(figs, {})
        self.assertAlmostEqual(m.capacity("NABIL", 2082), 20.0)
        self.assertAlmostEqual(m.capacity("SCB", 2082), 16.0)
        rows = {r["symbol"]: r for r in e.report(figs, {}, {}, {})["rows"]}
        self.assertAlmostEqual(rows["NABIL"]["preference"], 0.02)
        self.assertNotIn("preference", rows["SCB"])

    def test_preference_dividend_is_paid_first(self):
        from core_analysis.services import expected_dividend as e
        fig = {**self._fig(200.0, 160.0), "shares": 8.0, "eps": (310.0 - 16.0) / 8}        # Rs 16 a year is missing from EPS
        figs = {("ADBL", 2081, 4): dict(fig), ("ADBL", 2082, 4): dict(fig)}
        self.assertAlmostEqual(e.Model(figs, {}).capacity("ADBL", 2082), (160 - 16) / 8)
        figs[("ADBL", 2082, 4)]["eps"] = 310.0 / 8                                         # one report alone proves nothing
        self.assertAlmostEqual(e.Model(figs, {}).capacity("ADBL", 2082), 20.0)

    def test_copied_reserve_lines_fall_back_to_retained_earnings(self):
        rows = {r["symbol"]: r for r in self._report()["rows"]}
        self.assertAlmostEqual(rows["HBL"]["capacity"], 8.0)      # not 0.5% from the copied line
        self.assertIn("copied", rows["HBL"]["notes"][0])
        self.assertTrue(any("10.50%" in n for n in rows["HBL"]["notes"]))
        self.assertIsNone(rows["SCB"]["estimate"])                # nothing filed

    def test_page(self):
        from core_analysis.services import expected_dividend as e
        with patch.object(e, "report", return_value=self._report()):
            r = self.client.get(reverse("expected_dividends"))
        self.assertContains(r, "NABIL")
        self.assertContains(r, "FY 2083/84 outlook, from Q1")
        with patch.object(e, "report", return_value=None):
            self.assertContains(self.client.get(reverse("expected_dividends")), "No full-year bank statements")


class KsDeriveTests(SimpleTestCase):
    """Bank KS derived from BS + IS when the KS block is not filed yet."""

    def test_period_arithmetic(self):
        from core_analysis.services import ks_derive as k
        from core_analysis.services.morningstar import _period_key
        self.assertEqual(k._shift("2026/27", 1, 1), ("2025/26", 4))
        self.assertEqual(k._shift("2026/27", 1, 4), ("2025/26", 1))
        self.assertEqual(k._shift("2026/27", 3, 2), ("2026/27", 1))
        self.assertEqual(k.kfi_period("2026/27", 1), "2083-06")
        self.assertEqual(k.kfi_period("2025/26", 4), "2083-03")
        self.assertGreater(_period_key(("2026/27", 1)), _period_key(("2025/26", 4)))

    def test_derive_matches_filed_formulas(self):
        """JBBL 2026/27 Q1, whose filed KS reads EPS 18.2139, BVPS 173.5923, shares 43957.86."""
        from unittest import mock

        from core_analysis.services import ks_derive as k
        bs = {"db_bs_101_total_assets": 79987796.67, "db_bs_300_shareholders_equity": 7630745.39,
              "db_bs_310_paid_up_capital": 4395785.886}
        is_ = {"db_is_401_interest_income": 1272985.361, "db_is_403_net_interest_income": 631807.59,
               "db_is_450_profit_loss_for_the_period": 200161.451,
               "db_is_461_net_profit_loss_as_per_profit_or_loss": 200161.451}
        st = {("JBBL", "2026/27", 1, "BS"): bs, ("JBBL", "2026/27", 1, "IS"): is_}
        for fy, q in (("2025/26", 1), ("2025/26", 2), ("2025/26", 3), ("2025/26", 4)):
            st[("JBBL", fy, q, "BS")] = dict(bs, db_bs_101_total_assets=75e6)
        st[("JBBL", "2025/26", 4, "IS")] = {"db_is_450_profit_loss_for_the_period": 1.0e6}
        st[("JBBL", "2025/26", 1, "IS")] = {"db_is_450_profit_loss_for_the_period": 0.2e6}
        carried = {"JBBL": (("2025/26", 4), {"db_ks_522_npl_to_total_loan": 0.07,
                                             "db_ks_521_capital_fund_to_rwa": 0.14,
                                             "db_ks_509_eps_annualized": 99.0})}
        with mock.patch.object(k, "_load", return_value=st), \
                mock.patch.object(k, "_latest_ks", return_value=carried):
            got = k.derive("Development Banks", ["JBBL"], "2026/27", 1)
        ks, note = got["JBBL"]
        pick = lambda frag: next(v for c, v in ks.items() if frag in c)
        self.assertAlmostEqual(pick("eps_annualized"), 18.2139, places=3)
        self.assertAlmostEqual(pick("book_value_per_share"), 173.5923, places=3)
        self.assertAlmostEqual(pick("outstanding_shares"), 43957.86, places=1)
        self.assertAlmostEqual(pick("return_on_equity"), (200161.451 + 1.0e6 - 0.2e6) / 7630745.39, places=6)
        self.assertEqual(pick("npl_to_total"), 0.07)
        # A carried EPS must never overwrite the derived one.
        self.assertNotIn("db_ks_509_eps_annualized", ks)
        self.assertIn("carried from the 2025/26 Q4 filing", note)

    def test_other_sectors_untouched(self):
        from core_analysis.services import ks_derive as k
        self.assertEqual(k.derive("Hydro Power", ["X"], "2026/27", 1), {})


class FundaKeyStatsQuarterGuardTests(SimpleTestCase):
    """KeyStats dated after both statements are a mislabel (NRM 2026/27 'Q4', Dec 2026)."""

    def _st(self, ks):
        stmt = [{"Year": "2025/26", "Quarter": 4}, {"Year": "2026/27", "Quarter": 1}]
        return {"keyStats": ks, "balanceSheet": stmt, "incomeStatement": stmt}

    def test_uses_matching_quarter_when_present(self):
        from core_analysis.services.funda_financials import _latest_ks_entry
        ks = [{"Year": "2026/27", "Quarter": 1, "NetIncome": 1}, {"Year": "2026/27", "Quarter": 4, "NetIncome": 2}]
        self.assertEqual(_latest_ks_entry(self._st(ks))["NetIncome"], 1)

    def test_relabels_when_only_the_mislabelled_entry_exists(self):
        from core_analysis.services.funda_financials import _latest_ks_entry
        e = _latest_ks_entry(self._st([{"Year": "2026/27", "Quarter": 4, "NetIncome": 2}]))
        self.assertEqual((e["Year"], e["Quarter"], e["NetIncome"]), ("2026/27", 1, 2))

    def test_normal_payload_untouched(self):
        from core_analysis.services.funda_financials import _latest_ks_entry
        ks = [{"Year": "2025/26", "Quarter": 4}, {"Year": "2026/27", "Quarter": 1, "NetIncome": 3}]
        self.assertEqual(_latest_ks_entry(self._st(ks))["NetIncome"], 3)


class RiskFreeRateTests(TestCase):
    """Sharpe, Sortino and alpha use NRB's 91-day T-bill averaged over the return period."""

    def setUp(self):
        from django.core.cache import cache
        from core_analysis.models import NrbRate, NrbRateValue
        cache.clear()
        self.addCleanup(cache.clear)
        self.bill = NrbRate.objects.create(rate_id=59, rate_type="SHORT_TERM_RATE", section="tbill", name="91 Days")
        self.add = lambda d, v, seq=0: NrbRateValue.objects.create(rate=self.bill, date=d, seq=seq, value=v)

    def test_no_readings_uses_the_fallback(self):
        from core_analysis.services import risk_free
        self.assertEqual(risk_free.rate(date(2026, 1, 1), date(2026, 12, 1)), risk_free.FALLBACK)

    def test_each_reading_holds_until_the_next(self):
        from core_analysis.services import risk_free
        self.add(date(2026, 1, 1), 4)
        self.add(date(2026, 1, 11), 0)              # no auction: not a 0% rate
        self.add(date(2026, 1, 21), 9, seq=0)
        self.add(date(2026, 1, 21), 2, seq=1)       # NRB's later value for the day is the current one
        # 1-20 Jan at 4%, 21-30 Jan at 2%
        self.assertAlmostEqual(risk_free.rate(date(2026, 1, 1), date(2026, 1, 30)), (20 * 0.04 + 10 * 0.02) / 30)
        # before the first reading and after the last one, the nearest reading stands
        self.assertAlmostEqual(risk_free.rate(date(2025, 12, 1), date(2025, 12, 31)), 0.04)
        self.assertAlmostEqual(risk_free.rate(date(2026, 3, 1), date(2026, 3, 31)), 0.02)
        self.assertAlmostEqual(risk_free.rate(date(2026, 1, 16), date(2026, 2, 4)), (5 * 0.04 + 15 * 0.02) / 20)

    def test_statistics_sharpe_uses_the_period_rate(self):
        import numpy as np
        import pandas as pd
        from core_analysis.services import quant_stats
        self.add(date(2020, 1, 1), 2)
        days = pd.bdate_range("2024-01-01", "2025-06-30")
        rng = np.random.default_rng(1)
        bench = pd.Series(1000 * np.cumprod(1 + rng.normal(0.0004, 0.01, len(days))), index=days)
        stock = pd.Series(500 * np.cumprod(1 + rng.normal(0.0006, 0.02, len(days))), index=days)
        out = quant_stats.risk_stats(stock, bench, 12, 240, days[-1])
        self.assertEqual(out["rf"], 2.0)
        w = quant_stats.weekly_pair(*[s[s.index >= pd.Timestamp(out["start"])] for s in (stock, bench)])
        ws = w["s"].to_numpy()
        yearly = np.prod(1 + ws) ** (52 / len(ws)) - 1
        self.assertAlmostEqual(out["sharpe"], (yearly - 0.02) / (ws.std(ddof=1) * 52 ** 0.5), places=2)

    def test_portfolio_uses_the_same_rate(self):
        from core_analysis.services import portfolio_analytics as pa
        self.add(date(2020, 1, 1), 2.5)
        weeks = [(2026, w) for w in range(1, 41)]
        idx = {w: 0.002 * ((i % 5) - 2) for i, w in enumerate(weeks)}
        stock = {"AAA": {w: 0.003 * ((i % 7) - 3) for i, w in enumerate(weeks)}}
        out = pa._performance_block({"AAA": 1.0}, stock, idx, 1.0)
        self.assertTrue(out["ok"])
        self.assertEqual(out["risk_free_pct"], 2.5)


class PortfolioNetWorthTests(TestCase):
    """Broker cash already spent on later purchases is not counted; face-value costs are flagged."""

    def setUp(self):
        from django.core.cache import cache
        from core_analysis.models import BrokerLedgerImport, BrokerLedgerTransaction, Holding, Portfolio
        cache.clear()
        user = get_user_model().objects.create_user(username="networth", password="StrongPass123!")
        self.pf = Portfolio.objects.create(user=user, name="Net worth", is_default=True)
        batch = BrokerLedgerImport.objects.create(portfolio=self.pf, source_name="x", file_sha256="a" * 64)
        BrokerLedgerTransaction.objects.create(
            portfolio=self.pf, import_batch=batch, date_ad=date(2026, 3, 16), transaction_type="deposit",
            particulars="Received from", credit=1000, balance=1000, fingerprint="b" * 64)
        Holding.objects.create(portfolio=self.pf, symbol="AAA", quantity=10, ltp=120)

    def _payload(self, wacc, modified):
        from core_analysis.models import HoldingCost
        from core_analysis.services.portfolio_analytics import build_portfolio_payload
        HoldingCost.objects.create(portfolio=self.pf, symbol="AAA", quantity=10, wacc_rate=wacc, modified=modified)
        return build_portfolio_payload(self.pf)

    def test_cash_is_left_out_when_shares_were_bought_later(self):
        acc = self._payload(90, "2026-07-09 13:16:44")["accounting"]
        self.assertEqual(acc["bought_after_ledger"], ["AAA"])
        self.assertFalse(acc["cash_counted"])
        self.assertEqual(acc["total_equity"], 1200.0)
        self.assertEqual(acc["cash_balance"], 1000.0)      # still reported

    def test_cash_is_counted_when_holdings_are_older_than_the_ledger(self):
        acc = self._payload(90, "2025-07-09 13:16:44")["accounting"]
        self.assertTrue(acc["cash_counted"])
        self.assertEqual(acc["total_equity"], 2200.0)

    def test_a_small_later_change_such_as_bonus_shares_keeps_the_cash(self):
        acc = self._payload(4, "2026-07-09 13:16:44")["accounting"]     # Rs 40 against Rs 1,000
        self.assertTrue(acc["cash_counted"])

    def test_face_value_cost_is_flagged(self):
        d = self._payload(100, "2025-07-09 13:16:44")
        self.assertEqual(d["cost"]["face_cost_pct"], 100.0)
        self.assertEqual(next(i for i in d["reliability"]["items"] if i["key"] == "pl")["grade"], "amber")

    def test_real_cost_is_not_flagged(self):
        d = self._payload(90, "2025-07-09 13:16:44")
        self.assertEqual(d["cost"]["face_cost_pct"], 0.0)
        self.assertEqual(next(i for i in d["reliability"]["items"] if i["key"] == "pl")["grade"], "green")

    def test_no_reconciliation_issues_without_a_ledger(self):
        self.client.force_login(self.pf.user)
        url = reverse("portfolio")
        self.assertContains(self.client.get(url), "WACC reconciliation ·")
        self.pf.ledger_imports.all().delete()
        self.assertNotContains(self.client.get(url), "WACC reconciliation ·")

    def test_rupee_amounts_use_lakh_commas(self):
        from core_analysis.templatetags.money import npr
        self.assertEqual([npr(v) for v in (0, 999, 1000, 100000, "10085212.88", -438417.75, None)],
                         ["0.00", "999.00", "1,000.00", "1,00,000.00", "1,00,85,212.88", "-4,38,417.75", ""])


class BankSpreadTests(TestCase):
    """Monthly interest spreads read from the banks' own pages (services/bank_spreads)."""

    def test_month_names_the_banks_use(self):
        from core_analysis.services.bank_spreads import month_no, period_in
        for n, words in {1: "Baisakh Baishakh", 2: "Jestha Jeth", 3: "Ashadh Ashad Asar Ashar Asadh", 4: "Shrawan",
                         5: "Bhadra", 6: "Ashwin Aswin Asoj Ashoj Aashoj", 7: "Kartik", 8: "Mangsir Mangshir Magsir",
                         9: "Poush Paush", 10: "Magh", 11: "Falgun", 12: "Chaitra"}.items():
            for w in words.split():
                self.assertEqual(month_no(w), n, w)
        self.assertEqual(period_in("Interest Spread for the period ended Kartik 2083 (as per NRB Regulation)"), "2083-07")
        self.assertEqual(period_in("Mangsir End 2083"), "2083-08")
        self.assertIsNone(period_in("Average Base Rate"))

    def test_closing_date_gives_the_month(self):
        from datetime import date
        from core_analysis.services.bank_spreads import ended_by
        self.assertEqual(ended_by(date(2026, 12, 15)), "2083-08")
        self.assertEqual(ended_by(date(2026, 1, 14)), "2082-09")
        self.assertEqual(ended_by(date(2026, 4, 13)), "2082-12")
        self.assertEqual(ended_by(date(2026, 1, 5)), "2082-08")

    def test_table_layouts(self):
        from core_analysis.services.bank_spreads import by_fiscal_year, by_month
        row = lambda *c: "<tr>" + "".join(f"<td>{x}</td>" for x in c) + "</tr>"
        self.assertEqual(by_month(row("2083", "Mangsir", "3.44%"), ["spread"]), {"2083-08": {"spread": 3.44}})
        self.assertEqual(by_month("<h3>Spread Rates of 2082</h3><table>" + row("Mangsir", "3.42%"), ["spread"]),
                         {"2082-08": {"spread": 3.42}})
        self.assertEqual(by_month(row("2083", "Kartik", "4.51%", "4.40%", "2.91%"), [None, "base_rate", "spread"]),
                         {"2083-07": {"base_rate": 4.40, "spread": 2.91}})
        fy = row("FY", "Mangsir", "Average", "Baisakh") + row("2082/83", "3.89", "9.99", "3.67") + row("2083/84", "3.32", "-", "-")
        self.assertEqual(by_fiscal_year(fy, "spread"),
                         {"2082-08": {"spread": 3.89}, "2083-01": {"spread": 3.67}, "2083-08": {"spread": 3.32}})

    def test_store_and_read(self):
        from datetime import date
        from core_analysis.services.bank_spreads import clean, latest_for, store
        found = clean({"2083-08": {"spread": 3.35}, "2083-09": {"spread": 3.3}, "2083-07": {"spread": 335.0}}, date(2026, 12, 28))
        self.assertEqual(found, {"2083-08": {"spread": 3.35}})       # Poush not over; 335 is a typing slip
        store("NMB", found, "bank")
        self.assertEqual(store("NMB", {"2083-08": {"spread": 9}}, "file"), [])   # the file never beats the bank
        store("SBL", {"2083-07": {"spread": 3.5}}, "file")
        got = latest_for(["NMB", "SBL"])
        self.assertEqual((got["NMB"]["spread"], got["NMB"]["spread_period"]), (3.35, "2083-08"))
        self.assertEqual((got["SBL"]["spread_period"], got["SBL"]["spread_origin"]), ("2083-07", "file"))
        self.assertNotIn("NMB", latest_for(["NMB"], upto="2083-07"))

    def test_backup_fills_gaps_only(self):
        from core_analysis.models import BankSpread
        from core_analysis.services.bank_spreads import parse_backup, store
        row = lambda cat, i, month, *v: (f'<tr data-name="x"><td><span class="stale-month-badge fresh-month-badge">{month}</span></td>' +
            "".join('<td class="num x">' + (f'<span class="rate-value" style="font-size:16px">{x}%</span><span>+0.01</span>' if x else "—") + "</td>" for x in v) +
            f'<td><a class="inst-site-btn" href="https://b.np/a?x=1&amp;y=2"></a><button data-cat="{cat}" data-id="{i}"></button></td></tr>')
        found, links, unknown = parse_backup(row("commercial_banks", "nmb", "Mangsir 2083", "4.80", "4.75", None) +
                                             row("development_banks", "garima", "Kartik 2083", "5.16", "5.08", "4.03") +
                                             row("finance_companies", "brandnew", "Kartik 2083", "5", "5", "4"))
        self.assertEqual(found, {"NMB": {"2083-08": {"base_rate": 4.75}},
                                 "GBBL": {"2083-07": {"base_rate": 5.08, "spread": 4.03}}})
        self.assertEqual((links["NMB"], unknown), ("https://b.np/a?x=1&y=2", ["brandnew"]))
        store("NMB", {"2083-08": {"spread": 3.35}}, "bank")
        store("NMB", {"2083-08": {"spread": 9.0, "base_rate": 4.75}}, "site")          # base filled, spread kept
        r = BankSpread.objects.get(symbol="NMB", period="2083-08")
        self.assertEqual((float(r.spread), r.origin, float(r.base_rate), r.base_origin), (3.35, "bank", 4.75, "site"))
        store("SBL", {"2083-08": {"spread": 3.45, "base_rate": 4.9}}, "file")
        store("SBL", {"2083-08": {"spread": 3.45, "base_rate": 4.8}}, "site")          # agrees / disagrees
        r = BankSpread.objects.get(symbol="SBL", period="2083-08")
        self.assertEqual((r.origin, float(r.base_rate), r.base_origin), ("site", 4.9, "file"))


class CompanyFundamentalsTests(TestCase):
    """Fundamentals -> Company fundamentals and Sector comparison."""

    HYDRO = {"hp_bs_100_paid_up_capital": 1000.0, "hp_bs_110_share_premium": 50.0, "hp_bs_120_reserves": 40.0,
             "hp_bs_130_long_term_liabilities": 500.0, "hp_bs_140_total_sources_of_funds": 1700.0,
             "hp_bs_280_total_short_term_liabilities": 100.0, "hp_bs_290_application_of_funds": 1700.0,
             "hp_is_400_income_from_sale_of_energy": 400.0, "hp_is_490_net_profit": 60.0}

    def test_a_hotels_quarter_alone_becomes_the_year_to_date(self):
        from core_analysis.services import company_fundamentals as cf
        report = lambda alone, whole, after, tax=0.0: {
            "ht_is_412_net_profit_loss_before_bonus_and_tax": alone, "ht_is_418_net_profit_loss_before_tax": whole,
            "ht_is_419_provision_for_income_tax_deferred_tax": tax, "ht_is_420_net_profit_after_tax": after,
            "ht_bs_101_capital_and_reserves": 900.0, "ht_bs_102_share_capital": 800.0, "ht_bs_103_reserve_and_surplus": 120.0}
        profit = lambda *a: cf.balance_reserves(report(*a))["ht_is_420_net_profit_after_tax"]
        self.assertEqual(profit(-13.7, -55.3, -13.7), -55.3)         # BANDIPUR, Q4 2082/83
        self.assertEqual(profit(134.1, 134.1, 82.5, 51.6), 82.5)     # an ordinary year
        self.assertEqual(profit(28.3, 134.1, 28.3, 51.6), 28.3)      # CGH, Q1 2083/84: the before-tax line is last year's
        self.assertEqual(cf.balance_reserves(report(1.0, 1.0, 1.0))["ht_bs_101_capital_and_reserves"], 920.0)

    def test_a_hotels_assets_are_before_current_liabilities(self):
        from core_analysis.services import company_fundamentals as cf
        hotel = {"ht_bs_200_assets": 700.0, "ht_bs_205_total_non_current_assets": 600.0, "ht_bs_217_total_current_assets": 150.0}
        self.assertEqual(cf.assets_of(hotel), 750.0)
        self.assertEqual(cf.assets_of({"ht_bs_200_assets": 700.0}), 700.0)

    def test_hydro_reserves_come_from_the_balance(self):
        from core_analysis.services import company_fundamentals as cf
        items = cf.balance_reserves(dict(self.HYDRO))
        self.assertEqual(items["hp_bs_120_reserves"], 150.0)        # filed 40 left out other equity
        self.assertEqual(cf.assets_of(items), 1800.0)               # current liabilities added back

    def test_twelve_months_and_annualised_profit(self):
        from core_analysis.services import company_fundamentals as cf
        self.assertEqual(cf.twelve_months(60, 1, 100, 40), 120)
        self.assertEqual(cf.twelve_months(60, 4, None, None), 60)
        self.assertIsNone(cf.twelve_months(60, 1, None, 40))
        items = cf.balance_reserves(dict(self.HYDRO))
        r = cf.company_row(items, {"hp_is_490_net_profit": 40.0}, {"hp_is_490_net_profit": 100.0}, 1, 240.0,
                           10.0, 0.0, 100.0, 5.0, {}, "general", "company")
        self.assertEqual((r["ttm"]["eps"], r["ann"]["eps"], r["bvps"]), (12.0, 24.0, 120.0))
        self.assertEqual((r["ttm"]["pe"], r["pb"]), (20.0, 2.0))
        self.assertAlmostEqual(r["profit_growth"], 0.5)
        self.assertAlmostEqual(r["net_margin"], 0.15)

    def test_a_loss_has_no_pe_and_growth_from_a_loss_is_blank(self):
        from core_analysis.services import company_fundamentals as cf
        items = cf.balance_reserves({**self.HYDRO, "hp_is_490_net_profit": -10.0})
        r = cf.company_row(items, {"hp_is_490_net_profit": -5.0}, {"hp_is_490_net_profit": -20.0}, 1, 240.0,
                           10.0, 0.0, 100.0, None, {}, "general", "company")
        self.assertIsNone(r["ttm"]["pe"])
        self.assertIsNone(r["profit_growth"])

    def test_unknown_names_answer_404(self):
        from unittest.mock import patch
        with patch("core_analysis.services.company_fundamentals.company", return_value={"ok": False, "error": "none"}) as c:
            self.assertEqual(self.client.get("/fundamentals/company/?symbol=nope").status_code, 404)
        c.assert_called_once_with("NOPE")
        self.assertEqual(self.client.get("/fundamentals/sector-compare/?sector=Nope").status_code, 404)

    def test_preference_dividend_comes_off_eps_and_roe(self):
        from core_analysis.services import company_fundamentals as cf
        items = {"cb_bs_100_share_capital": 1000.0, "cb_bs_110_paid_up_capital": 1000.0, "cb_bs_120_total_equity": 2000.0, "cb_is_400_net_profit": 200.0}
        row = lambda **kw: cf.company_row(items, {}, {}, 4, 300.0, 10.0, 0.0, 100, None, {}, "bank", "bank", **kw)
        plain, after = row(), row(pref_dividend=50.0)
        self.assertAlmostEqual(plain["ann"]["eps"], 20.0)
        self.assertAlmostEqual(after["ann"]["eps"], 15.0)
        self.assertAlmostEqual(after["ann"]["roe"] / plain["ann"]["roe"], 0.75)

    def test_kalash_fill_lines_and_full_year_check(self):
        from core_analysis.services import kalash_fundamentals as kf
        line = lambda n, v: {"name": n, "level": 0, "value": v}
        got = kf.fill_lines("Hydro Power", "BS", [line("Paid up Capital", 300.0), line("Total Equity", 280.0),
                                                 line("Sources of Fund", 460.0)])
        self.assertEqual(got, {"hp_bs_120_reserves": -20.0, "hp_bs_140_total_sources_of_funds": 460.0})
        year = [line(n, 100.0) for n in "abcdef"]
        self.assertTrue(kf.looks_like_full_year([line(n, 98.0) for n in "abcdef"], year))
        self.assertFalse(kf.looks_like_full_year([line(n, 27.0) for n in "abcdef"], year))


class IntrinsicValueTests(SimpleTestCase):
    """Fundamentals -> Intrinsic value (services/intrinsic_value.py)."""

    @staticmethod
    def _x(**over):
        """A bank with 1 crore shares: EPS 20, book value 160, ROE 12.5%, price 400."""
        return {"s": "AAA", "sector": "Commercial Banks", "financial": True, "shares": 10000.0, "eps": 20.0, "bvps": 160.0, "roe": 0.125,
                "sales": 50.0, "eps_avg": 18.0, "growth": (0.05, 0.05, 2022), "forward": 22.0, "dividend": 10.0, "cash_payout": 0.4,
                "intangible": 20000.0, "current": None, "liabilities": None, "cash_flows": [], "last_year": 2025, "price": 400.0, **over}

    MED = {"Commercial Banks": {"pe": (15.0, 19, False), "pb": (1.5, 19, False), "ps": (4.0, 19, False)}}

    def _values(self, x, **kw):
        from core_analysis.services import intrinsic_value as iv
        return {m["key"]: m for m in iv.methods(x, 0.045, self.MED, **kw)}

    def test_every_method_by_hand(self):
        m = self._values(self._x())                                  # r = 4.5% + 6.5% = 11%, g = 4%, payout = 1 - 4/12.5 = 68%
        want = {"book": 160, "tangible": 158, "graham": (22.5 * 20 * 160) ** 0.5, "graham_growth": 20 * 18.5 * 4.4 / 4.5, "epv": 18 / 0.11,
                "sector_pe": 300, "sector_pb": 240, "sector_ps": 200, "just_pe": 20 * 0.68 * 1.04 / 0.07, "just_fwd": 22 * 0.68 / 0.07,
                "just_pb": 160 * 0.085 / 0.07, "ddm": 10 / 0.07}
        for key, value in want.items():
            self.assertAlmostEqual(m[key]["value"], value, places=6, msg=key)
        self.assertIsNone(m["ncav"]["value"])                        # a bank has no current assets
        self.assertIsNone(m["fcfe"]["value"])
        self.assertEqual(m["just_pe"]["how"], "20.00 × 68.00% × (1 + 4.00%) ÷ (11.00% − 4.00%) = 202.06")
        self.assertEqual(m["book"]["how"], "Rs 160.00 crore ÷ 1,00,00,000 shares = 160.00")
        self.assertEqual(m["sector_pe"]["how"], "20.00 × 15.00 (19 companies) = 300.00")
        self.assertEqual({k: v["weight"] for k, v in m.items() if v["weight"]}["residual"], 3)

    def test_residual_income_fades_to_the_return_asked_for(self):
        from core_analysis.services import intrinsic_value as iv
        rows = iv.residual_income(100.0, 0.21, 0.11, 0.04)
        self.assertAlmostEqual(rows[0][1], 0.20)
        self.assertAlmostEqual(rows[0][4], 9.0 / 1.11)
        self.assertAlmostEqual(rows[1][2], 104.0)
        self.assertAlmostEqual(rows[-1][3], 0.0)
        self.assertAlmostEqual(iv.residual_income(100.0, -0.09, 0.11, 0.04)[1][2], 93.0)      # a loss shrinks the book

    def test_a_loss_or_low_return_rules_methods_out(self):
        m = self._values(self._x(eps=-5.0, roe=-0.03, forward=-4.0, dividend=0.0))
        self.assertEqual({k for k, v in m.items() if v["value"] is not None}, {"book", "tangible", "epv", "sector_pb", "sector_ps", "residual"})
        self.assertIn("loss", m["graham"]["why"])
        m = self._values(self._x(roe=0.03))                          # growth is then held to its own 3%: nothing left to pay out
        self.assertIsNone(m["just_pe"]["value"])
        self.assertAlmostEqual(m["ddm"]["value"], 10 / 0.08)
        self.assertIsNone(self._values(self._x(), r=0.05, g=0.045)["ddm"]["value"])           # the two are too close
        m = self._values(self._x(roe=None))                          # a profit, but equity below zero on average over the year
        self.assertEqual([m[k]["value"] for k in ("just_pe", "just_fwd", "just_pb", "residual")], [None] * 4)
        self.assertAlmostEqual(m["sector_pe"]["value"], 300)

    def test_blend_verdict_and_confidence(self):
        from core_analysis.services import intrinsic_value as iv
        ms = lambda *v: [{"key": str(i), "name": f"M{i}", "weight": w, "value": x} for i, (w, x) in enumerate(v)]
        b = iv.blend(self._x(price=100.0), ms((1, 90.0), (1, 100.0), (2, 110.0), (0, 999.0), (1, -5.0), (1, None)))
        self.assertAlmostEqual(b["value"], 102.5)
        self.assertEqual((b["n"], b["verdict"], b["confidence"], b["driver"]), (3, "Fairly valued", "Low", None))
        self.assertIsNone(iv.blend(self._x(), ms((1, 90.0), (1, 100.0)))["value"])
        b = iv.blend(self._x(price=900.0), ms((1, 700.0), (1, 780.0), (1, 800.0), (1, 5000.0)))
        self.assertEqual((b["verdict"], b["driver"]["name"], b["driver"]["verdict"]), ("Undervalued", "M3", "Overvalued"))
        self.assertAlmostEqual(b["driver"]["without"], 760.0)
        self.assertEqual(iv.blend(self._x(), ms(*[(1, 100.0 + i) for i in range(6)]))["confidence"], "High")
        self.assertEqual([iv.verdict(p, 100.0, 1) for p in (85, 86, 114, 115)], ["Undervalued", "Fairly valued", "Fairly valued", "Overvalued"])
        self.assertEqual(iv.verdict(10, 100.0, 0), "Loss-making")
        self.assertEqual(iv.verdict(None, 100.0, 5), "Not enough data")

    def test_medians_fall_back_to_the_whole_market(self):
        from core_analysis.services import intrinsic_value as iv
        cs = [self._x(price=p) for p in (200.0, 300.0, 400.0)] + [self._x(sector="Tradings", price=1000.0, eps=-1.0)]
        m = iv.medians(cs)
        self.assertEqual(m["Commercial Banks"]["pe"], (15.0, 3, False))
        self.assertEqual(m["Tradings"]["pe"], (15.0, 3, True))
        self.assertEqual(m["Tradings"]["pb"][1:], (4, True))

    def test_balance_sheet_lines_of_each_layout(self):
        from core_analysis.services.intrinsic_value import balance
        got = balance({"hp_bs_170_net_fixed_assets": 900.0, "hp_bs_200_work_in_progress": 50.0, "hp_bs_250_total_current_assets": 80.0,
                       "hp_bs_210_cash_at_hand": 30.0, "hp_bs_280_total_short_term_liabilities": 60.0, "hp_bs_130_long_term_liabilities": 400.0})
        self.assertEqual(got, {"fixed": 950.0, "current": 80.0, "cash": 30.0, "owed": 60.0, "short": 0.0, "debt": 400.0})
        maker = {"mfg_bs_120_total_non_current_assets": 700.0, "mfg_bs_112_financial_assets": 40.0, "mfg_bs_150_total_current_assets": 300.0,
                 "mfg_bs_144_cash_and_cash_equivalents": 20.0, "mfg_bs_350_total_current_liabilities": 250.0, "mfg_bs_341_borrowings": 100.0,
                 "mfg_bs_310_secured_loan": 60.0}
        self.assertEqual(balance(maker)["fixed"], 660.0)             # some reports have no plant line
        maker["mfg_bs_110_property_plant_and_equipment"] = 500.0
        self.assertEqual(balance(maker), {"fixed": 500.0, "current": 300.0, "cash": 20.0, "owed": 250.0, "short": 100.0, "debt": 160.0})
        self.assertEqual(balance(maker, whole=True)["fixed"], 660.0)
        hotel = {"ht_bs_201_net_fixed_assets": 500.0, "ht_bs_217_total_current_assets": 90.0, "ht_bs_214_cash_and_bank": 10.0,
                 "ht_bs_305_total_current_liabilities": 70.0, "ht_bs_304_short_term_loans": 20.0, "ht_bs_104_medium_and_long_term_loans": 200.0,
                 "ht_bs_105_secured_loan": 200.0}
        self.assertEqual(balance(hotel)["debt"], 220.0)              # the heading and its line are the same loan
        # short-term investments sit with cash, wherever the layout files them; long-term ones do not
        self.assertEqual(balance({**hotel, "ht_bs_211_investments": 30.0, "ht_bs_203_investments": 7.0})["cash"], 40.0)
        ntc = {"ot_te_bs_120_property": 500.0, "ot_te_bs_140_total_current_asset": 90.0, "ot_te_bs_134_cash_cash_equivalents": 10.0,
               "ot_te_bs_320_total_current_liabilities_and_provision": 70.0, "ot_te_bs_122_investments": 8.0}
        self.assertEqual(balance({**ntc, "ot_te_bs_136_investments": 30.0})["cash"], 40.0)
        self.assertEqual(balance({**ntc, "ot_tr_bs_116_investments": 25.0})["cash"], 35.0)
        trader = {"tr_bs_111_property_plant_and_equipment": 5.0, "tr_bs_150_total_current_assets": 50.0, "tr_bs_144_cash_and_cash_equivalents": 4.0,
                  "tr_bs_260_total_current_liabilities": 20.0, "tr_bs_116_investments": 9.0, "tr_bs_146_other_receivables_other_financial_assets": 6.0}
        self.assertEqual(balance(trader)["cash"], 4.0)
        self.assertIsNone(balance({"tr_bs_111_property_plant_and_equipment": 5.0}))

    def test_free_cash_flow_and_growth(self):
        from core_analysis.services import intrinsic_value as iv
        sheet = lambda fixed, current, cash, owed, debt, **more: {"hp_bs_170_net_fixed_assets": fixed, "hp_bs_250_total_current_assets": current,
            "hp_bs_210_cash_at_hand": cash, "hp_bs_280_total_short_term_liabilities": owed, "hp_bs_130_long_term_liabilities": debt, **more}
        c = iv.cash_flow(sheet(920.0, 120.0, 50.0, 40.0, 380.0, hp_is_490_net_profit=100.0, hp_is_470_2_depreciation=30.0), sheet(900.0, 90.0, 40.0, 30.0, 400.0))
        self.assertEqual((c["spending"], c["working"], c["borrowing"], c["free"]), (50.0, 10.0, -20.0, 50.0))
        rows, after = iv.cash_projection(10.0, 0.10, 0.14, 0.02)
        self.assertAlmostEqual(rows[0][1], 11.0)
        self.assertAlmostEqual(after, 10 * 1.1 ** 5 * 1.02 / 0.12 / 1.14 ** 5)
        self.assertAlmostEqual(iv.cash_growth({"roe": 0.08, "cash_payout": 0.5}, 0.02), 0.04)
        self.assertEqual(iv.eps_growth({2020: 100.0, 2025: 400.0}, 2025)[0], 0.15)            # held to 15%
        self.assertEqual(iv.eps_growth({2022: 100.0, 2025: 50.0}, 2025)[0], 0.0)
        self.assertIsNone(iv.eps_growth({2023: 100.0, 2025: 50.0}, 2025))                      # under three years apart
        self.assertIsNone(iv.eps_growth({2020: 100.0, 2025: -50.0}, 2025))

    def test_company_inputs(self):
        from core_analysis.services import intrinsic_value as iv
        row = {"symbol": "AAA", "name": "A Ltd", "shares": 1000.0, "pref": 0.0, "pref_dividend": 20.0, "period": "2083/84 Q1", "behind": False,
               "ttm": {"eps": 0.10}, "ann": {"eps": 0.2}, "bvps": 1.0, "raised": 0.0, "face": 100, "share_note": ""}
        report = lambda current, profit, **more: {"hp_bs_170_net_fixed_assets": 900.0, "hp_bs_250_total_current_assets": current, "hp_bs_210_cash_at_hand": 10.0,
            "hp_bs_280_total_short_term_liabilities": 60.0, "hp_bs_120_reserves": 0.0, "hp_bs_110_paid_up_capital": 1000.0, "hp_is_490_net_profit": profit, **more}
        rep = {("AAA", 2026, 1): report(100.0, 30.0), ("AAA", 2025, 1): report(100.0, 30.0), ("AAA", 2025, 4): report(100.0, 120.0),
               ("AAA", 2024, 4): report(100.0, 140.0), ("AAA", 2023, 4): report(5000.0, 80.0)}
        x = iv.company_inputs(row, "Hydro Power", "company", rep, {("AAA", 2025): (6.0, 6.0)}, 0.11, (0.05, "our estimate"))
        self.assertAlmostEqual(x["eps_avg"], (100 + 120 + 60) / 3 / 1000)                      # after the preference dividend
        self.assertEqual([c["year"] for c in x["cash_flows"]], [2025])                         # 2024 swings by more than its own equity
        self.assertAlmostEqual(x["cash_payout"], 60 / 340)
        self.assertFalse(x["financial"])
        fund = {k: {**v, "inv_bs_210_fund_deposits": 9000.0} for k, v in rep.items()}
        self.assertTrue(iv.company_inputs(row, "Investment", "company", fund, {}, None, (None, ""))["financial"])
        # right-share money is in book value but not in the equity the profit was earned on
        paid = iv.company_inputs({**row, "bvps": 1.5, "raised": 500.0}, "Hydro Power", "company", rep, {}, None, (None, ""))
        self.assertEqual((paid["bvps"], paid["roe"]), (1.5, x["roe"]))

    def test_twelve_months_without_last_years_quarter(self):
        from core_analysis.services import intrinsic_value as iv
        row = {"symbol": "AAA", "name": "A Ltd", "shares": 1000.0, "pref": 0.0, "pref_dividend": 0.0, "period": "2083/84 Q1", "behind": False,
               "ttm": {"eps": None}, "ann": {"eps": 0.12}, "bvps": 1.0, "raised": 0.0, "face": 100, "share_note": ""}
        report = lambda profit, sales: {"hp_is_490_net_profit": profit, "hp_is_400_income_from_sale_of_energy": sales, "hp_bs_100_paid_up_capital": 1000.0}
        rep = {("AAA", 2026, 1): report(30.0, 100.0), ("AAA", 2025, 4): report(80.0, 200.0)}
        x = iv.company_inputs(row, "Hydro Power", "company", rep, {}, None, (None, ""))
        self.assertAlmostEqual(x["eps"], (30 + 80 * 0.75) / 1000)                              # this quarter + three quarters of last year
        self.assertAlmostEqual(x["sales"], (100 + 200 * 0.75) / 1000)
        self.assertEqual(x["eps_basis"], "part")
        x = iv.company_inputs(row, "Hydro Power", "company", {k: v for k, v in rep.items() if k[1] == 2026}, {}, None, (None, ""))
        self.assertEqual((x["eps"], x["eps_basis"]), (0.12, "x4"))

    def test_dividend_is_last_years_until_it_is_declared(self):
        from core_analysis.services.intrinsic_value import expected_dividend
        d = {"declared": None, "estimate": 12.0, "next": 13.0}
        self.assertEqual(expected_dividend(d, 100, "2082/83", "2083/84"), (12.0, "our estimate for 2082/83, not declared yet"))
        self.assertEqual(expected_dividend({**d, "declared": 11.0}, 50, "2082/83", "2083/84"), (6.5, "our estimate for 2083/84"))
        self.assertEqual(expected_dividend(None, 100, "a", "b"), (None, "no estimate"))

    def test_numbers_in_words(self):
        from core_analysis.services import intrinsic_value as iv
        self.assertEqual([iv.num(1234567.891), iv.num(-0.001), iv.num(-1234.5, 1), iv.num(999)], ["12,34,567.89", "0.00", "−1,234.5", "999.00"])
        self.assertEqual(iv.crore(15000.0), "Rs 1.50 crore")
        self.assertEqual((iv.nepali_day("2026-12-29"), iv.nepali_day(None)), ("14 Poush 2083", ""))

    def test_last_cash_dividend(self):
        from core_analysis.services.intrinsic_value import last_cash
        paid = {("AAA", 2023): (0.0, 30.0), ("AAA", 2025): (10.0, 0.0), ("AAA", 2024): (5.0, 12.0), ("BBB", 2025): (0.0, 50.0)}
        self.assertEqual(last_cash(paid, "AAA", 100), (2024, 12.0))                            # a bonus alone is not cash
        self.assertEqual(last_cash(paid, "BBB", 10), (2025, 5.0))
        self.assertIsNone(last_cash(paid, "CCC", 100))

    def test_page_answers(self):
        from core_analysis.services import intrinsic_value as iv
        x = self._x(name="A Bank", period="2083/84 Q1", behind=False, note="", eps_basis="", old_price="", face=100, eps_years=[[2025, 18.0]], dividend_from="our estimate", last_cash=[2024, 7.5])
        data = {"ok": True, "rf": {"rate": 0.045, "auctions": 233, "first": "", "last": ""}, "companies": [x], "medians": self.MED, "price_date": "2026-12-28",
                "left_out": [{"symbol": "OLD", "why": "no recent statements", "sector": "Finance"}]}
        with patch.object(iv, "priced", return_value=data):
            row = self.client.get("/fundamentals/intrinsic/").json()["rows"][0]
            one = self.client.get("/fundamentals/intrinsic/?symbol=aaa").json()
            self.assertEqual((one["value"], one["verdict"]), (row["value"], row["verdict"]))
            used = [m for m in one["methods"] if m["used"]]
            self.assertAlmostEqual(sum(m["weight"] * m["value"] for m in used) / one["weight"], one["value"], places=1)
            self.assertEqual(len(one["residual"]), 10)
            facts = {f[0]: f[1:] for f in one["facts"]}
            self.assertEqual(facts["Last cash dividend, FY 2081/82"][0], "7.50")
            self.assertEqual((facts["Tangible book a share"][0], facts["Bond yield, Graham"][0], one["price_bs"], one["roe"]), ("158.00", "4.50%", "13 Poush 2083", 0.125))
            self.assertTrue(all(len(g[1]) == len(one["test"]["starts"]) for g in one["test"]["groups"]))
            own = self.client.get("/fundamentals/intrinsic/?symbol=AAA&r=15&g=3").json()
            self.assertEqual((own["r"], own["g_limit"], own["own_rates"]), (0.15, 0.03, True))
            self.assertLess(own["value"], one["value"])
            for bad in ("r=99", "g=x", "r=nan"):
                self.assertEqual(self.client.get("/fundamentals/intrinsic/?symbol=AAA&" + bad).status_code, 400, bad)
            missing = self.client.get("/fundamentals/intrinsic/?symbol=OLD")
            self.assertEqual(missing.status_code, 404)
            self.assertIn("no recent statements", missing.json()["error"])
        with patch.object(iv, "priced", return_value={"ok": False, "error": "none"}):
            self.assertEqual(self.client.get("/fundamentals/intrinsic/").status_code, 503)


class SectorOutlookTests(TestCase):
    """Banks (NRB) -> P&L and dividends for all sectors (services/sector_outlook.py)."""

    @staticmethod
    def _r(sales, cost, profit):
        return {"hp_is_400_income_from_sale_of_energy": sales, "hp_is_410_cost_of_production": cost, "hp_is_490_net_profit": profit}

    def test_projected_lines_still_add_up(self):
        from core_analysis.services import sector_outlook as so
        rep = {("A", 2026, 1): self._r(120.0, 40.0, 80.0), ("A", 2025, 1): self._r(100.0, 50.0, 50.0),
               ("A", 2025, 4): self._r(500.0, 300.0, 200.0)}
        p = so.project(rep, "A", 2026, 1)
        self.assertAlmostEqual(p["pace"], 1.1)                      # halfway to +20% sales
        self.assertAlmostEqual(p["best"], 80 + 150 * 1.1)
        total = {c[10:]: v[2] for c, v in p["lines"].items()}
        self.assertAlmostEqual(total["income_from_sale_of_energy"] - total["cost_of_production"], total["net_profit"])
        self.assertIsNone(so.project(rep, "A", 2025, 1))             # no year before it

    def test_pace_is_held_and_needs_sales(self):
        from core_analysis.services import sector_outlook as so
        self.assertAlmostEqual(so.pace(self._r(900.0, 0, 0), self._r(100.0, 0, 0)), 1.175)
        self.assertEqual(so.pace(self._r(900.0, 0, 0), self._r(0.0, 0, 0)), 1.0)

    def test_a_missing_line_is_not_projected(self):
        from core_analysis.services import sector_outlook as so
        rep = {("A", 2026, 1): self._r(120.0, None, 80.0), ("A", 2025, 1): self._r(100.0, 50.0, 50.0), ("A", 2025, 4): self._r(500.0, 300.0, 200.0)}
        self.assertEqual(so.project(rep, "A", 2026, 1)["lines"]["hp_is_410_cost_of_production"], (None, None, None, 300.0))

    def test_dividend_rule(self):
        from core_analysis.services import sector_outlook as so
        self.assertEqual(so.dividend(10.0, 20.0, 0.5, False), 10.0)
        self.assertEqual(so.dividend(10.0, -1.0, 0.5, False), 0.0)     # a loss
        self.assertEqual(so.dividend(10.0, 20.0, 0.5, True), 0.0)      # equity below capital
        self.assertIsNone(so.dividend(10.0, None, 0.5, False))
        eps, paid = {2025: 20.0, 2024: -5.0, 2023: 10.0}, {2025: 10.0, 2023: 50.0}
        self.assertAlmostEqual(so.payout(eps.get, lambda y: paid.get(y, 0.0), 2026), (0.5 + 1.2) / 2)
        self.assertIsNone(so.payout({}.get, lambda y: 0.0, 2026))

    def test_dividend_score_counts_paying_and_the_size(self):
        from core_analysis.services import sector_outlook as so
        s = so.dividend_score([(10.0, 5.0, 8.0), (0.0, 5.0, 0.0), (4.0, 0.0, 0.0)])
        self.assertAlmostEqual(s["right"], 200 / 3)
        self.assertEqual((s["miss"], s["miss_last"]), (2.0, 3.0))

    def test_sureness_and_unknown_sector(self):
        from core_analysis.services import sector_outlook as so
        self.assertEqual([so.sureness(v) for v in (None, 25, 26, 51)], [None, "fair", "rough", "weak"])
        self.assertEqual(self.client.get("/nrb/api/outlook/?sector=Nope").status_code, 404)


class CalendarNoticeTests(SimpleTestCase):
    """Reading AGM dates out of the text companies file with NEPSE."""

    def notice(self, meeting, book="", published="2026-12-20", title="AGM notice", **kw):
        from core_analysis.services.market_calendar import parse_notice
        body = (f"Annual General Meeting of ABC Fiscal Year: 2082-2083 AGM Type: {kw.get('kind', 'AGM')} "
                f"AGM Date: {meeting} AGM No: 12" + (f" Book Close Date: {book}" if book else ""))
        return parse_notice({"id": 1, "symbol": "ABC", "companyName": "Abc Ltd", "title": title, "body": body,
                             "publishedAt": published + "T10:00:00", "filePath": "a b.pdf"})

    def test_month_first(self):
        n = self.notice("1/14/2027", "12/31/2026")
        self.assertEqual((n["meeting_date"], n["bookclose_date"]), (date(2027, 1, 14), date(2026, 12, 31)))
        self.assertEqual((n["label"], n["kind"], n["fiscal_year"]), ("12th AGM", "AGM", "2082-2083"))

    def test_nepali_date_is_converted(self):
        self.assertEqual(self.notice("9/30/2083")["meeting_date"], date(2027, 1, 14))

    def test_day_first_when_month_first_makes_no_sense(self):
        self.assertEqual(self.notice("14/01/2027", "03/01/2027")["bookclose_date"], date(2027, 1, 3))
        # 8/10 could be 10 Aug or 8 Oct: a notice of 16 Sep announces the one still ahead.
        self.assertEqual(self.notice("08/10/2026", published="2026-09-16")["meeting_date"], date(2026, 10, 8))

    def test_minutes_are_about_a_past_meeting(self):
        n = self.notice("8/10/2026", published="2026-09-16", title="Minutes of the AGM")
        self.assertEqual((n["meeting_date"], n["is_minutes"]), (date(2026, 8, 10), True))

    def test_book_close_before_the_notice_is_dropped(self):
        self.assertIsNone(self.notice("1/8/2027", "12/1/2026", published="2026-12-16")["bookclose_date"])

    def test_text_without_a_date_is_not_a_meeting(self):
        from core_analysis.services.market_calendar import parse_notice
        self.assertIsNone(parse_notice({"id": 2, "symbol": "ABC", "title": "Board change", "body": "",
                                        "publishedAt": "2026-12-20T10:00:00"}))

    def test_sharesansar_row(self):
        from core_analysis.services.market_calendar import parse_sharesansar
        r = parse_sharesansar({"symbol": "<a href='x'>SSHL</a>", "companyname": "<a>Shiva</a>", "agm": "9TH AND 10TH AGM",
                               "venue_time": "<p>Kwality&nbsp;Banquet (11:00 AM)</p>", "bookclose_date": "2026-12-02 [Closed]",
                               "meeting_date": "2026-12-31", "agenda": "<p>Auditor &amp; more</p>"}, "2082/2083")
        self.assertEqual((r["symbol"], r["label"], r["venue"], r["agenda"], r["bookclose_date"]),
                         ("SSHL", "9th and 10th AGM", "Kwality Banquet (11:00 AM)", "Auditor & more", date(2026, 12, 2)))


class CalendarFestivalTests(TestCase):
    """Tithi and festivals on the market calendar come from the Nepali calendar tables."""
    TODAY = date(2026, 12, 30)

    @classmethod
    def setUpTestData(cls):
        from core_analysis.models import MarketHoliday
        from core_analysis.services import nepali_calendar as nc
        nc.load({k: v for k, v in nc.read_file().items() if k[0] == 2083})
        MarketHoliday.objects.create(date=cls.TODAY, name="Tamu Lhosar")

    def test_month_has_the_tithi_and_the_full_festival_list(self):
        from core_analysis.services import market_calendar as mc
        m = mc.month("2026-12", today=self.TODAY)
        self.assertEqual({d["date"]: d["tithi"] for d in m["days"]}["2026-12-30"], "Saptami")
        fest = {e["date"]: e for e in m["events"] if e["kind"] == "festival"}
        self.assertEqual(fest["2026-12-24"]["text"], "Yomari Punhi:, Thinla Punhi:")
        self.assertIn("Dhanya Purnima", fest["2026-12-24"]["all"])
        self.assertEqual(fest["2026-12-30"]["text"], "Tamu Lhochar")
        self.assertIn("Tamu Lhosar", fest["2026-12-30"]["find"])                        # NEPSE's spelling
        self.assertTrue(m["tithi"])

    def test_a_festival_does_not_close_the_market(self):
        from core_analysis.services import market_calendar as mc
        days = {d["date"]: d for d in mc.month("2027-01", today=self.TODAY)["days"]}
        self.assertTrue(days["2027-01-15"]["open"])         # Maghe Sankranti, not on NEPSE's list in this test
        self.assertFalse(days["2026-12-30"]["open"])

    def test_a_month_without_a_list_says_so_and_still_opens(self):
        from core_analysis.services import market_calendar as mc
        m = mc.month("2027-06", today=self.TODAY)
        self.assertEqual((m["tithi"], {d["tithi"] for d in m["days"]}), (False, {""}))
        self.assertIn("2026-12-31", [e["date"] for e in mc.coming(7, self.TODAY)["events"] if e["kind"] == "festival"])


class CalendarTests(TestCase):
    TODAY = date(2026, 12, 30)                              # Wednesday, a holiday

    @classmethod
    def setUpTestData(cls):
        from core_analysis.models import CompanyProfile, MarketHoliday, NepseMarketIndex, ProposedDividend
        MarketHoliday.objects.create(date=cls.TODAY, name="Tamu Lhosar")
        CompanyProfile.objects.create(symbol="ABC", security_name="Abc Limited", sector_name="Finance")
        for i, d in enumerate((date(2026, 12, 28), date(2026, 12, 29))):
            NepseMarketIndex.objects.create(api_id=i + 1, business_date=d, sector_name="NEPSE Index",
                                            open_index=1, high_index=1, low_index=1, close_index=1,
                                            absolute_change=0, percentage_change=0, turnover_values=0,
                                            turnover_volume=0, total_transaction=0, number_52_weeks_high=1,
                                            number_52_weeks_low=1, created_at=datetime(2026, 12, 29, tzinfo=timezone.utc))
        ProposedDividend.objects.create(source_id=1, symbol="ABC", company_name="Abc", fiscal_year="2082/2083",
                                        bonus_percent=5, cash_percent=1, bookclose_date=date(2026, 12, 31))

    def note(self, key, day, published=None, source="nepse", **kw):
        from core_analysis.models import MeetingNotice
        kw = {"symbol": "ABC", "kind": "AGM", "label": "12th AGM", "fiscal_year": "2082-2083", **kw}
        return MeetingNotice.objects.create(source=source, source_key=str(key), meeting_date=day, published=published, **kw)

    def one(self, kind, **kw):
        from core_analysis.services import market_calendar as mc
        got = [e for e in mc.events(date(2026, 12, 1), date(2027, 3, 31), self.TODAY) if e["kind"] == kind]
        self.assertEqual(len(got), 1, got)
        return got[0]

    def test_last_day_to_buy_skips_holidays(self):
        e = self.one("book")
        self.assertEqual((e["date"], e["last_buy"], e["late"]), ("2026-12-31", "2026-12-29", True))
        last = self.one("last")
        self.assertEqual((last["date"], last["book"], last["bonus"]), ("2026-12-29", "2026-12-31", 5.0))

    def test_last_day_shows_when_the_book_closes_after_the_shown_days(self):
        from core_analysis.services import market_calendar as mc
        got = mc.events(date(2026, 12, 27), date(2026, 12, 29), self.TODAY)
        self.assertEqual([(e["kind"], e["date"]) for e in got], [("last", "2026-12-29")])

    def test_dividend_without_its_own_date_uses_the_meeting_notice(self):
        from core_analysis.models import ProposedDividend
        ProposedDividend.objects.create(source_id=2, symbol="XYZ", fiscal_year="2082/2083", cash_percent=3)
        self.note(1, date(2027, 1, 14), date(2026, 12, 20), symbol="XYZ", bookclose_date=date(2027, 1, 6))
        from core_analysis.services import market_calendar as mc
        got = {e["kind"]: e for e in mc.events(date(2027, 1, 1), date(2027, 1, 31), self.TODAY) if e["symbol"] == "XYZ"}
        self.assertEqual((got["book"]["cash"], got["last"]["date"]), (3.0, "2027-01-05"))

    def test_weekends_and_holidays_are_closed(self):
        from core_analysis.services.market_calendar import Days
        d = Days(date(2026, 12, 20), date(2027, 1, 10))
        self.assertEqual([d.why_closed(x) for x in (self.TODAY, date(2026, 12, 31), date(2027, 1, 2), date(2027, 1, 3))],
                         ["Tamu Lhosar", "", "Weekend", "Weekend"])
        self.assertTrue(d.is_open(date(2026, 12, 29)))       # traded
        self.assertFalse(d.is_open(date(2026, 12, 24)))      # past weekday without a session

    def test_two_sources_make_one_meeting(self):
        self.note(1, date(2027, 1, 14), date(2026, 12, 20), file_path="a b.pdf")
        self.note("x", date(2027, 1, 14), source="sharesansar", venue="Hall (11:00 AM)", agenda="Auditor")
        e = self.one("agm")
        self.assertEqual((e["name"], e["venue"], e["other_date"], e["listed"]), ("Abc Limited", "Hall (11:00 AM)", "", True))
        self.assertTrue(e["pdf"].endswith("a%20b.pdf"))

    def test_later_notice_moves_the_meeting_and_minutes_do_not(self):
        self.note(1, date(2027, 1, 5), date(2026, 12, 10))
        self.note(2, date(2027, 1, 14), date(2026, 12, 20))
        self.note(3, date(2027, 1, 13), date(2027, 1, 20), is_minutes=True)
        e = self.one("agm")
        self.assertEqual((e["date"], e["moved_from"]), ("2027-01-14", "2027-01-05"))

    def test_meeting_moved_by_months_is_not_shown_twice(self):
        self.note(1, date(2027, 1, 5), date(2026, 12, 10))
        self.note(2, date(2027, 3, 10), date(2026, 12, 28))
        self.assertEqual(self.one("agm")["date"], "2027-03-10")

    def test_disagreement_is_shown_with_nepse_first(self):
        self.note(1, date(2027, 1, 14), date(2026, 12, 20))
        self.note("x", date(2027, 1, 15), source="sharesansar")
        e = self.one("agm")
        self.assertEqual((e["date"], e["other_date"]), ("2027-01-14", "2027-01-15"))

    def test_agm_and_sgm_stay_apart(self):
        self.note(1, date(2027, 1, 14), date(2026, 12, 20))
        self.note(2, date(2027, 1, 14), date(2026, 12, 20), kind="SGM", label="SGM")
        self.assertEqual((self.one("agm")["label"], self.one("sgm")["label"]), ("12th AGM", "SGM"))

    def test_book_close_is_listed_once(self):
        self.note(1, date(2027, 1, 14), date(2026, 12, 20), bookclose_date=date(2027, 1, 1))
        self.assertEqual((self.one("book")["date"], self.one("book")["meeting"]), ("2026-12-31", "2027-01-14"))

    def test_month_views(self):
        from core_analysis.services import market_calendar as mc
        m = mc.month("2026-12", today=self.TODAY)
        self.assertEqual((m["title"], m["sub"], m["prev"], m["next"]), ("December 2026", "Mangsir – Poush 2083", "2026-11", "2027-01"))
        self.assertEqual((m["days"][0]["date"], len(m["days"]) % 7), ("2026-11-29", 0))
        b = mc.month("2083-09", True, self.TODAY)
        inside = [d for d in b["days"] if d["in"]]
        self.assertEqual((b["title"], inside[0]["date"], inside[-1]["date"]), ("Poush 2083", "2026-12-16", "2027-01-14"))
        self.assertEqual(mc.month("", True, self.TODAY, day=date(2026, 12, 5))["key"], "2083-08")
        for bad in ("", "x", "2026-13", "1900-01", "9999-01"):
            self.assertEqual(mc.month(bad, today=self.TODAY)["key"], "2026-12", bad)

    def test_quarter_ends(self):
        from core_analysis.services.market_calendar import quarter_ends
        self.assertEqual(quarter_ends(date(2026, 7, 1), date(2027, 1, 31)), {
            date(2026, 7, 16): "Fiscal year 2082/83 ends", date(2026, 10, 17): "Quarter 1 of 2083/84 ends",
            date(2027, 1, 14): "Quarter 2 of 2083/84 ends"})

    def test_empty_holiday_answer_keeps_the_old_list(self):
        from core_analysis.models import MarketHoliday
        from core_analysis.services.market_calendar import save_holidays
        self.assertEqual(save_holidays([], 2026), 0)
        self.assertEqual(MarketHoliday.objects.count(), 1)
        save_holidays([{"holidayDate": "2026-12-25", "holidayDescription": "Christmas Day"}], 2026)
        self.assertEqual(list(MarketHoliday.objects.values_list("name", flat=True)), ["Christmas Day"])

    def test_pages(self):
        r = self.client.get("/calendar/")
        self.assertContains(r, "Market&nbsp;Calendar")
        self.assertEqual(self.client.get("/calendar/api/month/?month=2083-09&cal=bs").json()["title"], "Poush 2083")
        self.assertEqual(self.client.get("/calendar/api/month/?day=2026-02-31").status_code, 200)
        self.assertEqual(self.client.get("/calendar/api/coming/?days=abc").status_code, 200)

    def test_one_source_down_does_not_stop_the_rest(self):
        from io import StringIO

        from django.core.management import call_command
        err, out = StringIO(), StringIO()
        base = "core_analysis.services.market_calendar."
        with patch(base + "_api", side_effect=OSError("down")), patch(base + "sync_sharesansar", return_value=3) as ss:
            call_command("sync_calendar", force=True, stdout=out, stderr=err)
        ss.assert_called_once()
        self.assertIn("NEPSE notices failed", err.getvalue())
        self.assertIn("ShareSansar AGM list: 3 rows", out.getvalue())


class NepaliCalendarReaderTests(SimpleTestCase):
    """services/nepali_calendar: reading one month page of the website, and the checks on the whole."""

    @staticmethod
    def page(start=date(2013, 6, 15), days=31, title="Asadh 2070", english="Jun/Jul 2013", listed="", red=(), shift=0):
        """The website's grid: 35 cells, so days that need a sixth row are printed in the first."""
        first, cells = (start.weekday() + 1) % 7, [""] * 35
        for i in range(days):
            d = start + timedelta(days=i)
            cells[(first + i) % 35] = (
                f'<div id="dashi"><font color=\'green\'>Saptami</font>&nbsp;</div><div id="nday"><font color='
                f"'{'red' if i + 1 in red else 'black'}' >{i + 1}</font></div>"
                f'<div id="eday"><br /><font>{(d + timedelta(days=shift)).day:02d}</font></div>'
                f'<div id="fest"><font>{"Bishwokarma Puja" if i == 0 else ""}</font></div>')
        return (f'<h1 id="yren" style="x"> {title} </h1><h2 id="entarikYr"> {english} </h2><div id="main">'
                + "".join(f'<div class="cells"  id="Cell1" onClick="funct(id)" >{c}</div>' for c in cells)
                + f'<!--end main--><div id="festivals"> Festivals: <br/>{listed}</div><!--end holi-->'
                  '<div id="bibah"><b>Marriage Dates:</b> 4, 5 and 40</div><div id="bratabandha">No Bratabandha Dates</div>')

    def read(self, **kw):
        from core_analysis.services import nepali_calendar as nc
        return nc.parse_month(self.page(**kw), 2070, 3)

    def test_a_month_that_wraps_into_the_first_row_is_read_in_order(self):
        m = self.read(red=(1, 2), listed="1 Bishwokarma Puja, Second name<br /> 5 Dutiya Shradda , 6 Tritiya Shradda")
        self.assertEqual((m["start"], m["days"]), (date(2013, 6, 15), 31))
        self.assertEqual(m["info"][1], {"tithi": "Saptami", "event": "Bishwokarma Puja",
                                        "details": "Bishwokarma Puja, Second name"})        # red only as a Saturday
        self.assertTrue(m["info"][2]["holiday"])
        self.assertEqual((m["info"][5]["details"], m["info"][6]["details"]), ("Dutiya Shradda", "Tritiya Shradda"))
        self.assertEqual([d for d, r in m["info"].items() if r.get("marriage")], [4, 5])

    def test_the_weekday_decides_when_the_english_date_is_a_day_off(self):
        for shift in (1, -1):
            m = self.read(shift=shift)
            self.assertEqual((m["start"], m["printed"]), (date(2013, 6, 15), date(2013, 6, 15 + shift)))

    def test_a_page_that_contradicts_itself_is_refused(self):
        for bad in ({"shift": 2}, {"title": "Asadh 2071"}, {"english": "Jun/Jul"}, {"days": 28}):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.read(**bad)

    def test_the_stored_calendar_is_unbroken_and_agrees_with_our_pages(self):
        from core_analysis.services import nepali_calendar as nc
        months = nc.read_file()
        self.assertEqual((min(months), max(months), len(months)), ((1992, 1), (2100, 12), 109 * 12))
        self.assertEqual(nc.check(months), [])
        self.assertEqual(nc.check_against(months), [])
        self.assertEqual(months[2083, 9]["start"], date(2026, 12, 16))
        self.assertEqual(months[2000, 1]["start"], date(1943, 4, 14))
        del months[2050, 5]
        self.assertIn("missing", nc.check(months)[0])

    def test_quarters_follow_the_fiscal_year(self):
        from core_analysis.services import nepali_calendar as nc
        self.assertEqual([nc.bs_quarter(2083, m) for m in (3, 4, 6, 7, 12)],
                         [(2082, 4), (2083, 1), (2083, 1), (2083, 2), (2083, 3)])
        self.assertEqual((nc.fiscal_year(2083), nc.fiscal_year(2099)), ("2083/84", "2099/00"))


class NepaliCalendarApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from core_analysis.services import nepali_calendar as nc
        nc.load({k: v for k, v in nc.read_file().items() if 2082 <= k[0] <= 2084})

    def get(self, path, status=200):
        r = self.client.get(f"/api/v1/calendar/{path}")
        self.assertEqual(r.status_code, status, r.content[:300])
        return r.json()

    def test_convert_both_ways(self):
        day = self.get("convert/?ad=2026-12-30")
        self.assertEqual((day["bs"], day["weekday"], day["bs_quarter"], day["ad_quarter"], day["holiday"]),
                         ("2083-09-15", "Wednesday", "2083/84 Q2", "2026 Q4", True))
        self.assertEqual(day["bs_text_np"], "१५ पुस २०८३")
        self.assertEqual(self.get("convert/?bs=2083-9-15"), day)
        self.assertEqual(self.get("days/2026-12-30/"), day)

    def test_wrong_dates_are_explained(self):
        self.assertIn("no such day", self.get("convert/?ad=2026-02-31", 400)["ad"])
        self.assertIn("Poush 2083 has 30 days", self.get("convert/?bs=2083-09-32", 400)["bs"])
        self.assertIn("covers BS 2082 to 2084", self.get("convert/?bs=2150-01-01", 404)["detail"])
        for path in ("convert/", "convert/?ad=2026-12-30&bs=2083-09-15", "convert/?ad=today", "month/?bs=2083-13",
                     "quarter/?bs=2083", "quarter/?bs=2083&q=5", "quarter/?bs=2083/85&q=1", "year/?ad=x",
                     "days/?date_from=x", "month/?ad=2026"):
            self.get(path, 400)
        self.get("days/2026-02-31/", 404)

    def test_months_quarters_and_years_add_up(self):
        m = self.get("month/?bs=2083-09")
        self.assertEqual((m["label"], m["days"], len(m["dates"]), m["ad_from"], m["bs_to"]),
                         ("Poush 2083", 30, 30, "2026-12-16", "2083-09-30"))
        self.assertEqual(self.get("month/?ad=2026-02")["days"], 28)
        q = self.get("quarter/?bs=2083/84&q=2")
        self.assertEqual((q["label"], q["bs_from"], q["bs_to"]), ("2083/84 Q2", "2083-07-01", "2083-09-30"))
        self.assertEqual([x["label"] for x in q["months"]], ["Kartik 2083", "Mangsir 2083", "Poush 2083"])
        self.assertEqual(sum(x["days"] for x in q["months"]), len(q["dates"]))
        self.assertEqual(self.get("quarter/?bs=2083&q=4")["bs_to"][:7], "2084-03")      # the year ends next Asadh
        self.assertEqual([x["ad_from"] for x in self.get("quarter/?ad=2026&q=4")["months"]], ["2026-10-01", "2026-11-01", "2026-12-01"])
        y = self.get("year/?bs=2083")
        self.assertEqual((len(y["months"]), len(y["fiscal_quarters"]), y["days"]), (12, 4, 365))
        self.assertEqual(self.get("year/?ad=2026")["days"], 365)

    def test_a_part_of_a_month_or_quarter_is_not_shown_as_whole(self):
        from core_analysis.models import NepaliCalendarPeriod as P
        self.get("month/?ad=2025-04", 404)                                              # the data starts on 14 April
        self.get("quarter/?ad=2025&q=2", 404)
        self.assertEqual(P.objects.filter(kind=P.BS_QUARTER).order_by("starts").first().label, "2081/82 Q4")

    def test_day_list_filters(self):
        got = self.get("days/?date_from=2026-12-16&date_to=2027-01-14&holiday=1")
        self.assertIn("2026-12-30", [d["ad"] for d in got["results"]])
        self.assertTrue(all(d["holiday"] for d in got["results"]))
        self.assertEqual(self.get("days/?date_from=2026-12-01&date_to=2026-12-31&search=lhochar")["count"], 1)

    def test_today_and_front_page(self):
        with patch("core_analysis.nepali_calendar_api.nepal_today", return_value=date(2026, 12, 30)):
            self.assertEqual(self.get("today/")["bs"], "2083-09-15")
        links = self.get("")
        self.assertEqual((links["covers"]["bs_from"], links["covers"]["bs_to"][:7]), ("2082-01-01", "2084-12"))
        for url in links["addresses"].values():
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_import_leaves_a_loaded_calendar_alone(self):
        from core_analysis.models import NepaliCalendarDay
        n, out = NepaliCalendarDay.objects.count(), StringIO()
        call_command("import_nepali_calendar", "--if-empty", stdout=out)
        self.assertIn("already loaded", out.getvalue())
        self.assertEqual(NepaliCalendarDay.objects.count(), n)


class PortfolioDatesTests(TestCase):
    """services/portfolio_dates: what the shares in one portfolio have coming."""
    TODAY = date(2026, 12, 30)                              # Wednesday, a holiday

    @classmethod
    def setUpTestData(cls):
        from core_analysis.models import CompanyProfile, MarketHoliday
        MarketHoliday.objects.create(date=cls.TODAY, name="Tamu Lhosar")
        for symbol, sector in (("ABC", "Finance"), ("FUND", "Mutual Fund"), ("XYZ", "Finance")):
            CompanyProfile.objects.create(symbol=symbol, security_name=f"{symbol} Limited", sector_name=sector)
        cls.user = get_user_model().objects.create_user(username="holder", password="StrongPass123!")
        cls.portfolio = Portfolio.objects.create(user=cls.user, name="Mine", is_default=True)
        for symbol, n in (("ABC", 125), ("FUND", 1000)):
            Holding.objects.create(portfolio=cls.portfolio, symbol=symbol, quantity=n)

    def dividend(self, symbol="ABC", close=date(2027, 1, 4), bonus=10, cash=5, **kw):
        from core_analysis.models import ProposedDividend
        n = ProposedDividend.objects.count() + 1
        return ProposedDividend.objects.create(source_id=n, symbol=symbol, company_name=symbol, bonus_percent=bonus,
                                               cash_percent=cash, bookclose_date=close,
                                               **{"fiscal_year": "2082/2083", "announcement_date": date(2026, 12, 20), **kw})

    def meeting(self, day, symbol="ABC", book=None):
        from core_analysis.models import MeetingNotice
        return MeetingNotice.objects.create(source="nepse", source_key=str(day.toordinal()), symbol=symbol, kind="AGM", label="12th AGM",
                                            fiscal_year="2082-2083", meeting_date=day, bookclose_date=book, published=date(2026, 12, 20))

    def build(self):
        from core_analysis.services import portfolio_dates
        return portfolio_dates.build(self.portfolio, self.TODAY)

    def test_one_row_joins_the_dividend_book_close_and_meeting(self):
        self.dividend()
        self.meeting(date(2027, 1, 14))
        self.dividend("XYZ")                                # not held
        got = self.build()
        self.assertEqual(len(got["rows"]), 1)
        r = got["rows"][0]
        self.assertEqual((r["symbol"], r["keep"]["date"], r["keep"]["text"]), ("ABC", date(2027, 1, 1), "in 2 days"))   # Mon close: Friday
        self.assertEqual((r["pays"]["shares"], r["pays"]["rupees"], r["pays"]["text"]), (12, 625.0, "10% bonus + 5% cash"))
        self.assertEqual((r["book"]["date"], r["meeting"]["date"], r["next"]), (date(2027, 1, 4), date(2027, 1, 14), date(2027, 1, 1)))
        self.assertEqual((got["keep"], got["shares"], got["rupees"]), (1, 12, 625.0))

    def test_a_fund_unit_pays_on_ten_rupees(self):
        self.dividend("FUND", bonus=None, cash=8)
        self.assertEqual(self.build()["rows"][0]["pays"]["rupees"], 800.0)              # 1,000 units, 8% of Rs 10

    def test_a_dividend_still_to_keep_comes_before_an_earlier_meeting(self):
        self.meeting(date(2026, 12, 31), "FUND")
        self.dividend()
        self.assertEqual([r["symbol"] for r in self.build()["rows"]], ["ABC", "FUND"])

    def test_after_the_last_day_it_is_no_longer_counted(self):
        self.dividend(close=date(2026, 12, 29))
        self.assertEqual(self.build()["rows"], [])                                      # over, and no meeting ahead
        self.meeting(date(2027, 1, 10))
        got = self.build()
        self.assertEqual((got["rows"][0]["keep"]["date"], got["keep"], got["rupees"]), (date(2026, 12, 28), 0, 0))
        self.assertEqual(got["rows"][0]["next"], date(2027, 1, 10))

    def test_meeting_without_dividend_and_undated_dividend(self):
        self.meeting(date(2027, 1, 10), book=date(2026, 12, 31))
        self.dividend("FUND", close=None)
        got = self.build()
        self.assertEqual((got["rows"][0]["pays"], got["rows"][0]["keep"], got["rows"][0]["book"]["date"]), (None, None, date(2026, 12, 31)))
        self.assertEqual([u["symbol"] for u in got["undated"]], ["FUND"])

    def test_the_page_shows_only_the_owners_dates(self):
        self.dividend()
        self.client.force_login(self.user)
        with patch("core_analysis.services.market_calendar.nepal_today", return_value=self.TODAY):
            html = self.client.get(reverse("portfolio")).content.decode()
            self.assertIn('id="pf-dates"', html)
            self.assertIn("12 bonus shares", html)
            other = get_user_model().objects.create_user(username="other", password="StrongPass123!")
            Holding.objects.create(portfolio=Portfolio.objects.create(user=other, name="Theirs", is_default=True), symbol="XYZ", quantity=5)
            self.client.force_login(other)
            html = self.client.get(reverse("portfolio")).content.decode()
        self.assertNotIn("12 bonus shares", html)
        self.assertIn("No book close or meeting is announced", html)

    def test_a_failure_never_stops_the_page(self):
        self.client.force_login(self.user)
        with patch("core_analysis.services.portfolio_dates.build", side_effect=RuntimeError), self.assertLogs(level="ERROR"):
            r = self.client.get(reverse("portfolio"))
        self.assertEqual(r.status_code, 200)
        self.assertNotIn('id="pf-dates"', r.content.decode())
