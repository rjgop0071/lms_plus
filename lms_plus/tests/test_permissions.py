"""
Access checks on lms_plus whitelisted APIs.

Run with:
    bench --site <site> run-tests --app lms_plus --module lms_plus.tests.test_permissions
"""

import frappe
from frappe.tests import IntegrationTestCase

from lms_plus.api import batch, enrollment, profile, reports, user as user_api

LEARNER = "phase0.learner@example.com"
OTHER_LEARNER = "phase0.other@example.com"
TEAM_MANAGER = "phase0.manager@example.com"
LMS_MANAGER = "phase0.lmsmanager@example.com"


def _make_user(email, roles):
    if frappe.db.exists("User", email):
        return
    doc = frappe.get_doc({
        "doctype": "User",
        "email": email,
        "first_name": email.split("@")[0],
        "send_welcome_email": 0,
        "roles": [{"role": r} for r in roles],
    })
    doc.flags.no_welcome_mail = True
    doc.insert(ignore_permissions=True)


class TestLMSPlusPermissions(IntegrationTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _make_user(LEARNER, ["LMS Student"])
        _make_user(OTHER_LEARNER, ["LMS Student"])
        _make_user(TEAM_MANAGER, ["Team Manager"])
        _make_user(LMS_MANAGER, ["LMS Manager"])
        # TEAM_MANAGER manages a cohort containing LEARNER only.
        frappe.get_doc({
            "doctype": "LMS Plus Cohort",
            "cohort_name": "phase0 team",
            "manager": TEAM_MANAGER,
            "is_active": 1,
            "members": [{"user": LEARNER}],
        }).insert(ignore_permissions=True)

    def tearDown(self):
        frappe.set_user("Administrator")

    # ── learner ────────────────────────────────────────────────────────────
    def test_learner_can_see_own_profile(self):
        frappe.set_user(LEARNER)
        self.assertEqual(profile.get_learner_profile()["user"]["email"], LEARNER)

    def test_learner_cannot_see_other_profile_or_report(self):
        frappe.set_user(LEARNER)
        with self.assertRaises(frappe.PermissionError):
            profile.get_learner_profile(OTHER_LEARNER)
        with self.assertRaises(frappe.PermissionError):
            reports.user_report(OTHER_LEARNER)

    def test_learner_cannot_run_aggregate_reports(self):
        frappe.set_user(LEARNER)
        for fn in (
            reports.user_learning_summary,
            reports.user_login_report,
            reports.course_completion_report,
            reports.user_progress_overview,
            reports.attendance_report,
        ):
            with self.subTest(fn=fn.__name__), self.assertRaises(frappe.PermissionError):
                fn()

    def test_learner_cannot_use_admin_apis(self):
        frappe.set_user(LEARNER)
        members = frappe.as_json([OTHER_LEARNER])
        calls = [
            lambda: batch.bulk_enroll_in_course("any-course", members),
            lambda: batch.bulk_remove_from_course("any-course", members),
            lambda: batch.bulk_add_students("any-batch", members),
            lambda: batch.bulk_remove_students("any-batch", members),
            lambda: batch.get_batch_students("any-batch"),
            lambda: enrollment.unenroll_user(OTHER_LEARNER, "any-course"),
            lambda: enrollment.bulk_enroll(frappe.as_json([{"user": OTHER_LEARNER, "course": "x"}])),
            lambda: user_api.deactivate_user(OTHER_LEARNER),
            lambda: user_api.create_user("A", "B", "phase0.new@example.com"),
        ]
        for i, call in enumerate(calls):
            with self.subTest(call=i), self.assertRaises(frappe.PermissionError):
                call()
        self.assertEqual(frappe.db.get_value("User", OTHER_LEARNER, "enabled"), 1)

    # ── team manager ───────────────────────────────────────────────────────
    def test_team_manager_sees_only_their_team(self):
        frappe.set_user(TEAM_MANAGER)
        self.assertEqual(profile.get_learner_profile(LEARNER)["user"]["email"], LEARNER)
        with self.assertRaises(frappe.PermissionError):
            profile.get_learner_profile(OTHER_LEARNER)

        users_in_report = {r.user for r in reports.user_progress_overview()}
        self.assertTrue(users_in_report <= {LEARNER}, users_in_report)

    def test_team_manager_cannot_use_admin_apis(self):
        frappe.set_user(TEAM_MANAGER)
        with self.assertRaises(frappe.PermissionError):
            user_api.deactivate_user(LEARNER)

    # ── LMS manager ────────────────────────────────────────────────────────
    def test_lms_manager_sees_everyone(self):
        frappe.set_user(LMS_MANAGER)
        self.assertEqual(profile.get_learner_profile(OTHER_LEARNER)["user"]["email"], OTHER_LEARNER)
        reports.user_learning_summary()  # must not raise

    def test_lms_manager_cannot_create_system_managers(self):
        frappe.set_user(LMS_MANAGER)
        with self.assertRaises(frappe.PermissionError):
            user_api.create_user("A", "B", "phase0.sysman@example.com", role="System Manager")
        with self.assertRaises(frappe.PermissionError):
            user_api.create_user("A", "B", "phase0.lmsadmin@example.com", role="LMS Manager")
