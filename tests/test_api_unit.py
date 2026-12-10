"""Contract tests runnable without a Bench installation.

The Frappe boundary is replaced, while the app's real API/check registry run.
Database and framework permission behavior still require the Bench suite.
"""

import importlib
from collections import Counter
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import DEFAULT, MagicMock, patch


ROOT = Path(__file__).resolve().parents[1]


class Row(dict):
    def __getattr__(self, name):
        return self.get(name)

    def __setattr__(self, name, value):
        self[name] = value


class ValidationError(Exception):
    pass


class PermissionError(Exception):
    pass


class DoesNotExistError(Exception):
    pass


class Document:
    def load_from_db(self):
        pass

    def _get_table_fields(self):
        pass


class TestHealthAPI(unittest.TestCase):
    def setUp(self):
        frappe = ModuleType("frappe")
        frappe._dict = Row
        frappe.ValidationError = ValidationError
        frappe.PermissionError = PermissionError
        frappe.DoesNotExistError = DoesNotExistError
        frappe.response = {}
        frappe.session = SimpleNamespace(user="accountant@example.test")
        frappe.conf = Row()
        frappe.get_roles = MagicMock(return_value=["Accounts Manager"])
        frappe.has_permission = MagicMock(return_value=True)
        self.permission_scopes = []

        def get_all(doctype, **kwargs):
            if doctype == "User Permission":
                return self.permission_scopes
            if kwargs.get("pluck") == "name":
                return [f"{doctype}-1", f"{doctype}-2"]
            return DEFAULT

        frappe.get_all = MagicMock(
            side_effect=get_all, return_value=[Row(name="Co", default_currency="USD")]
        )
        frappe.get_list = MagicMock(return_value=[Row(total=2)])
        self.metadata = {}

        def get_meta(doctype):
            if doctype not in self.metadata:
                meta = Row(fields=[], issingle=False)
                meta.get_table_fields = lambda: [
                    field for field in meta.fields if field.fieldtype == "Table"
                ]
                meta.has_field = lambda field: True
                meta.get_fieldnames_with_value = lambda **kwargs: [
                    field.fieldname
                    for field in meta.fields
                    if field.fieldtype != "Table"
                ]
                meta.get_permitted_fieldnames = lambda **kwargs: [
                    field.fieldname for field in meta.fields if not field.permlevel
                ]
                meta.get_permlevel_access = lambda **kwargs: [0]
                self.metadata[doctype] = meta
            return self.metadata[doctype]

        frappe.get_doc = MagicMock(side_effect=Row)
        frappe.get_meta = MagicMock(side_effect=get_meta)
        frappe.get_hooks = MagicMock(return_value={})
        frappe.db = SimpleNamespace(
            count=MagicMock(return_value=2),
            exists=MagicMock(return_value=False),
            get_values=MagicMock(
                side_effect=lambda _doctype, filters, *_args, **_kwargs: (
                    [Row(name=name) for name in filters["name"][1]]
                    if "name" in filters
                    else []
                ),
            ),
        )
        frappe.log_error = MagicMock()
        frappe.sendmail = MagicMock()
        frappe.only_for = MagicMock()

        def throw(message, exc):
            raise exc(message)

        def whitelist(**kwargs):
            def decorate(fn):
                fn.allowed_methods = kwargs.get("methods")
                return fn

            return decorate

        frappe.throw = throw
        frappe.whitelist = whitelist
        utils = ModuleType("frappe.utils")
        for name in (
            "add_days",
            "date_diff",
            "getdate",
            "today",
            "get_url",
            "get_url_to_form",
        ):
            setattr(utils, name, MagicMock())
        utils.flt = lambda value, precision=None: (
            round(float(value or 0), precision) if precision else float(value or 0)
        )
        utils.now_datetime = lambda: datetime(2026, 11, 13, 7, 0)
        document = ModuleType("frappe.model.document")
        document.Document = Document
        document.get_controller = MagicMock(return_value=Document)
        package = ModuleType("books_health")
        package.__path__ = [str(ROOT / "books_health")]
        self.modules = patch.dict(
            sys.modules,
            {
                "frappe": frappe,
                "frappe.utils": utils,
                "frappe.model": ModuleType("frappe.model"),
                "frappe.model.document": document,
                "books_health": package,
            },
        )
        self.modules.start()
        for name in ("books_health.api", "books_health.checks"):
            sys.modules.pop(name, None)
        self.addCleanup(self.modules.stop)
        self.frappe = frappe
        self.api = importlib.import_module("books_health.api")
        self.checks = importlib.import_module("books_health.checks")
        self.scan_patch = patch.object(self.checks, "run_all", return_value=[])
        self.scan = self.scan_patch.start()
        self.addCleanup(self.scan_patch.stop)

    def assert_error(self, code, exception=ValidationError, **kwargs):
        with self.assertRaises(exception):
            self.api.get_books_health(**{"company": "Co", **kwargs})
        self.assertEqual(self.frappe.response["error_code"], code)
        self.scan.assert_not_called()

    def test_get_only_and_explicit_company(self):
        self.assertEqual(self.api.get_books_health.allowed_methods, ["GET"])
        self.assert_error("invalid_argument", company="")

    def test_omitted_company_returns_structured_validation_error(self):
        with self.assertRaises(ValidationError):
            self.api.get_books_health()
        self.assertEqual(self.frappe.response["error_code"], "invalid_argument")
        self.frappe.get_all.assert_not_called()
        self.scan.assert_not_called()

    def test_guest_cannot_scan_or_enumerate_companies(self):
        self.frappe.session.user = "Guest"
        self.assert_error("forbidden", PermissionError)
        self.frappe.get_all.assert_not_called()

    def test_non_accounting_user_cannot_scan(self):
        self.frappe.get_roles.return_value = ["Employee"]
        self.assert_error("forbidden", PermissionError)

    def test_multiple_companies_are_rejected_before_scanning(self):
        self.frappe.get_all.return_value = [
            Row(name="Co", default_currency="USD"),
            Row(name="Other", default_currency="USD"),
        ]
        self.assert_error("unsupported_scope")

    def test_foreign_company_is_not_available(self):
        self.assert_error("forbidden", PermissionError, company="Other")

    def test_non_usd_company_is_not_mislabelled(self):
        self.frappe.get_all.return_value = [Row(name="Co", default_currency="EUR")]
        self.assert_error("unsupported_scope")

    def test_foreign_currency_records_are_rejected(self):
        self.frappe.db.exists.side_effect = lambda doctype, filters: (
            doctype == "Payment Entry"
        )
        self.assert_error("unsupported_scope")

    def test_source_doctype_permission_is_required(self):
        self.frappe.has_permission.side_effect = lambda doctype, permission: (
            doctype != "Deleted Document"
        )
        self.assert_error("forbidden", PermissionError)

    def test_restricted_secondary_source_records_are_rejected(self):
        self.frappe.get_list.side_effect = lambda doctype, **kwargs: [
            Row(total=1 if doctype == "Supplier" else 2)
        ]
        self.assert_error("forbidden", PermissionError)

    def test_scope_checks_every_source_used_by_global_checks(self):
        self.assertEqual(
            self.api.authorized_scope("Co"), {"company": "Co", "currency": "USD"}
        )
        checked = {call.args[0] for call in self.frappe.has_permission.call_args_list}
        self.assertEqual(checked, set(self.api.SOURCE_DOCTYPES))
        self.assertIn("Deleted Document", checked)
        self.assertIn("Payment Ledger Entry", checked)

    def test_scoped_timesheet_document_denial_overrides_a_matching_list_count(self):
        self.permission_scopes = ["Timesheet"]
        self.frappe.has_permission.side_effect = (
            lambda _doctype, _permission, *, doc=None, **_: (
                not doc or doc.name != "Timesheet-2"
            )
        )

        self.assert_error("forbidden", PermissionError)

        self.frappe.has_permission.assert_any_call(
            "Timesheet",
            "read",
            doc=Row(doctype="Timesheet", name="Timesheet-2"),
            ignore_share_permissions=True,
        )

    def test_scoped_timesheet_with_missing_source_record_fails_closed(self):
        self.permission_scopes = ["Timesheet"]

        self.frappe.db.get_values.side_effect = None
        self.frappe.db.get_values.return_value = [Row(name="Timesheet-1")]
        self.assert_error("forbidden", PermissionError)
        self.frappe.get_doc.assert_not_called()

    def test_scoped_timesheet_checks_each_document_across_batches(self):
        self.permission_scopes = ["Timesheet"]
        timesheet = self.frappe.get_meta("Timesheet")
        timesheet.fields = [
            Row(
                fieldname="time_logs",
                fieldtype="Table",
                options="Timesheet Detail",
                permlevel=0,
            )
        ]

        def get_values(doctype, filters, *args, **kwargs):
            if doctype == "Timesheet":
                return [Row(name=name) for name in filters["name"][1]]
            self.assertEqual(filters["parenttype"], "Timesheet")
            self.assertEqual(filters["parentfield"], "time_logs")
            return [Row(parent=name, project="P1") for name in filters["parent"][1]]

        self.frappe.db.get_values.side_effect = get_values
        with patch.object(self.api, "DOCUMENT_READ_BATCH_SIZE", 1):
            self.api.get_books_health("Co")

        self.assertEqual(self.frappe.db.get_values.call_count, 4)
        documents = [
            call.kwargs["doc"]
            for call in self.frappe.has_permission.call_args_list
            if "doc" in call.kwargs
        ]
        self.assertEqual(
            [doc.name for doc in documents], ["Timesheet-1", "Timesheet-2"]
        )
        for doc in documents:
            self.assertEqual(doc.time_logs, [Row(parent=doc.name, project="P1")])

    def test_custom_document_loader_keeps_native_loading(self):
        self.permission_scopes = ["Timesheet"]

        class CustomDocument(Document):
            def load_from_db(self):
                pass

        self.frappe.get_doc.side_effect = lambda doctype, name: Row(
            doctype=doctype, name=name
        )
        with patch.object(self.api, "get_controller", return_value=CustomDocument):
            self.api.get_books_health("Co")

        self.frappe.db.get_values.assert_not_called()
        self.frappe.get_doc.assert_any_call("Timesheet", "Timesheet-2")
        self.frappe.has_permission.assert_any_call(
            "Timesheet",
            "read",
            doc=Row(doctype="Timesheet", name="Timesheet-2"),
            ignore_share_permissions=True,
        )

    def test_source_record_hooks_cannot_be_bypassed_by_equal_counts(self):
        self.frappe.get_hooks.return_value = {"Sales Invoice": ["custom.permission"]}
        self.assert_error("forbidden", PermissionError)
        self.frappe.get_all.assert_not_called()

    def test_wildcard_or_child_record_hooks_fail_closed(self):
        for doctype in ("*", "Timesheet Detail", "Project Referrer"):
            with self.subTest(doctype=doctype):
                self.frappe.get_hooks.return_value = {doctype: ["custom.permission"]}
                self.assert_error("forbidden", PermissionError)

    def test_hidden_outstanding_amount_is_denied_despite_row_access(self):
        self.frappe.get_meta("Sales Invoice").fields = [
            Row(
                fieldname="outstanding_amount",
                fieldtype="Currency",
                permlevel=9,
            )
        ]
        self.assert_error("forbidden", PermissionError)
        self.frappe.get_all.assert_not_called()

    def test_hidden_secondary_child_field_is_denied(self):
        self.frappe.get_meta("Sales Invoice Item").fields = [
            Row(
                fieldname="rate",
                fieldtype="Currency",
                permlevel=9,
            )
        ]
        self.assert_error("forbidden", PermissionError)

    def test_hidden_parent_table_is_denied_even_when_child_fields_are_readable(self):
        self.frappe.get_meta("Sales Invoice").fields = [
            Row(
                fieldname="timesheets",
                fieldtype="Table",
                options="Sales Invoice Timesheet",
                permlevel=9,
            )
        ]
        self.assert_error("forbidden", PermissionError)

    def test_invalid_page_arguments_never_scan(self):
        for kwargs in (
            {"limit": 0},
            {"limit": 201},
            {"limit": True},
            {"limit": "1.5"},
            {"offset": -1},
            {"offset": "1e2"},
            {"offset": sys.maxsize + 1},
            {"offset": "9" * 10000},
        ):
            with self.subTest(
                kwargs={key: str(value)[:30] for key, value in kwargs.items()}
            ):
                self.assert_error("invalid_argument", **kwargs)

    def test_string_false_does_not_include_info(self):
        result = self.api.get_books_health("Co", include_info="false")
        self.scan.assert_called_once_with(include_info=False, log_errors=False)
        self.assertEqual(result["currency"], "USD")
        self.assertEqual(result["status"], "complete")
        self.assertEqual(
            datetime.fromisoformat(result["generated_at"]).utcoffset(), timedelta(0)
        )

    def test_nonboolean_info_flag_rejected(self):
        self.assert_error("invalid_argument", include_info=1.0)

    def test_pages_contain_stable_fields_and_total(self):
        self.scan.return_value = [
            Row(
                severity=self.checks.REVIEW,
                severity_code="review",
                check_id="overdue_invoices",
                doctype="Sales Invoice",
                name=f"INV-{i}",
                party="Client",
                amount=i,
                detail="Review invoice.",
            )
            for i in range(5)
        ]
        result = self.api.get_books_health("Co", limit="2", offset="1")
        self.assertEqual(
            [row["name"] for row in result["findings"]], ["INV-1", "INV-2"]
        )
        self.assertEqual(result["total"], 5)
        self.assertTrue(result["has_more"])
        self.assertEqual(result["findings"][0]["severity"], "review")
        self.assertEqual(result["findings"][0]["check_id"], "overdue_invoices")

    def test_pagination_reaches_findings_beyond_the_old_offset_limit(self):
        self.scan.return_value = [
            Row(
                check_id="overdue_invoices",
                severity_code="review",
                doctype="Sales Invoice",
                name=f"INV-{i:06d}",
            )
            for i in range(100201)
        ]

        page = self.api.get_books_health("Co", limit=200, offset="100000")
        self.assertEqual(len(page["findings"]), 200)
        self.assertTrue(page["has_more"])

        final = self.api.get_books_health("Co", limit=200, offset="100200")
        self.assertEqual([row["name"] for row in final["findings"]], ["INV-100200"])
        self.assertFalse(final["has_more"])

    def test_unbilled_hours_ids_distinguish_projects_and_survive_changes(self):
        self.scan_patch.stop()
        rows = [
            Row(
                name="TS-1",
                project=project,
                customer="Client",
                amount=100,
                hours=2,
                employee_name="Engineer",
                first="2026-09-01",
                last="2026-09-01",
            )
            for project in ("Project A", "Project B")
        ]
        with (
            patch.object(self.checks, "CHECKS", [self.checks.unbilled_timesheets]),
            patch.object(
                self.checks,
                "_timesheet_billed_projects",
                return_value={"Project A", "Project B"},
            ),
            patch.object(
                self.checks, "_invoices_with_unlinked_hours", return_value=[]
            ) as invoices,
        ):
            self.frappe.db.sql = MagicMock(return_value=rows)
            initial = self.api.get_books_health("Co")["findings"]
            rows.reverse()
            for row in rows:
                row.update(amount=200, employee_name="Renamed Engineer")
            invoices.return_value = [Row(name="INV-1", unlinked_hours=2)]
            updated = self.api.get_books_health("Co")["findings"]

        self.assertEqual(len(initial), 2)
        self.assertEqual(len({row["finding_id"] for row in initial}), 2)
        self.assertEqual(
            [row["finding_id"] for row in initial],
            [row["finding_id"] for row in updated],
        )
        self.assertEqual([row["severity"] for row in updated], ["review", "review"])
        self.assertEqual([row["amount"] for row in updated], [200, 200])
        self.assertTrue(all("Renamed Engineer" in row["detail"] for row in updated))

    def test_failure_outside_page_still_sets_partial_failure(self):
        self.scan.return_value = [
            Row(
                severity=self.checks.ACTION,
                severity_code="action",
                check_id=f"check_{i}",
                doctype="Error Log",
                name=None,
                party=None,
                amount=None,
                detail="Check failed.",
                error_code="check_failed" if i == 2 else None,
            )
            for i in range(3)
        ]
        result = self.api.get_books_health("Co", limit=1)
        self.assertEqual(result["status"], "partial_failure")
        self.assertEqual(result["failed_checks"], ["check_2"])

    def test_pagination_preserves_multiple_findings_for_the_same_check_and_document(
        self,
    ):
        base = dict(
            severity=self.checks.ACTION,
            severity_code="action",
            check_id="referral_fees",
            doctype="Sales Invoice",
            name="INV-1",
            detail="Missing referral bill.",
        )
        self.scan.return_value = [
            Row(**base, party="Referrer B", amount=20, identity=("INV-1", "REF-1")),
            Row(**base, party="Referrer A", amount=10, identity=("INV-1", "REF-2")),
            Row(**base, party="Referrer A", amount=10, identity=("INV-1", "REF-3")),
        ]
        whole = self.api.get_books_health("Co", limit=200)
        pages = [self.api.get_books_health("Co", limit=1, offset=i) for i in range(3)]

        def identity(row):
            return json.dumps(row, sort_keys=True)

        self.assertEqual(
            Counter(map(identity, whole["findings"])),
            Counter(identity(page["findings"][0]) for page in pages),
        )
        self.assertEqual(whole["total"], 3)
        self.assertEqual(len({row["finding_id"] for row in whole["findings"]}), 3)
        self.assertEqual(
            sorted(page["findings"][0]["party"] for page in pages),
            ["Referrer A", "Referrer A", "Referrer B"],
        )

    def test_check_ids_and_severity_codes_do_not_depend_on_prose(self):
        self.scan_patch.stop()

        def renamed_implementation():
            return [
                self.checks.finding(
                    self.checks.REVIEW,
                    "Translated display label",
                    "Sales Invoice",
                    "INV-1",
                    "Text",
                )
            ]

        with (
            patch.object(self.checks, "CHECKS", [renamed_implementation]),
            patch.object(
                self.checks, "CHECK_IDS", {renamed_implementation: "public_stable_id"}
            ),
        ):
            rows = self.checks.run_all()
        self.assertEqual(rows[0].check_id, "public_stable_id")
        self.assertEqual(rows[0].severity_code, "review")

    def test_failing_check_has_structured_code_and_stable_id(self):
        self.scan_patch.stop()

        def broken():
            raise RuntimeError("private diagnostic")

        with (
            patch.object(self.checks, "CHECKS", [broken]),
            patch.object(self.checks, "CHECK_IDS", {broken: "stable_check"}),
        ):
            rows = self.checks.run_all()
        self.assertEqual(rows[0].check_id, "stable_check")
        self.assertEqual(rows[0].error_code, "check_failed")
        self.assertNotIn("private diagnostic", rows[0].detail)

    def test_read_only_scan_does_not_write_error_logs(self):
        self.scan_patch.stop()

        def broken():
            raise RuntimeError("private diagnostic")

        with patch.object(self.checks, "CHECKS", [broken]):
            rows = self.checks.run_all(log_errors=False)
        self.frappe.log_error.assert_not_called()
        self.assertEqual(rows[0].error_code, "check_failed")


if __name__ == "__main__":
    unittest.main()
