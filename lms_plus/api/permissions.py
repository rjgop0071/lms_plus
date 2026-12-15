"""
Server-side access checks shared by every lms_plus whitelisted API.

The lms_plus portal hides admin controls in the browser, but whitelisted
methods can be called directly by any logged-in user, so every API that
reads other people's data or changes enrolments must check here.

Who can do what:
- LMS admins (LMS Manager, Moderator, System Manager, Administrator):
  everything, for every learner.
- Team Managers: read-only access to the learners on their team.
- Everyone else: only their own data.
"""

import frappe
from frappe import _

LMS_ADMIN_ROLES = ("LMS Manager", "Moderator", "System Manager")
COURSE_AUTHOR_ROLES = (*LMS_ADMIN_ROLES, "Course Creator")
TEAM_MANAGER_ROLE = "Team Manager"


def is_lms_admin(user: str | None = None) -> bool:
    user = user or frappe.session.user
    if user == "Administrator":
        return True
    return bool(set(LMS_ADMIN_ROLES) & set(frappe.get_roles(user)))


def require_lms_admin():
    """Throw PermissionError unless the current user is an LMS admin."""
    if not is_lms_admin():
        frappe.throw(_("Only LMS Managers can do this."), frappe.PermissionError)


def require_course_author(course: str):
    """LMS admins, or a Course Creator who is an instructor on this course."""
    if is_lms_admin():
        return
    user = frappe.session.user
    if "Course Creator" in frappe.get_roles(user) and frappe.db.exists(
        "Course Instructor", {"parent": course, "parenttype": "LMS Course", "instructor": user}
    ):
        return
    frappe.throw(_("You are not allowed to edit course {0}.").format(course), frappe.PermissionError)


def get_team_members(manager: str | None = None) -> set[str]:
    """
    Users a Team Manager is responsible for:
    - direct reportees in HRMS (Employee.reports_to), and
    - members of batches where the manager is set as custom_manager, and
    - members of active LMS Plus Cohorts the manager owns.
    """
    manager = manager or frappe.session.user
    members: set[str] = set()

    if frappe.db.exists("DocType", "Employee"):
        employee = frappe.db.get_value("Employee", {"user_id": manager}, "name")
        if employee:
            members.update(
                u for u in frappe.get_all("Employee", filters={"reports_to": employee}, pluck="user_id") if u
            )

    batches = frappe.get_all("LMS Batch", filters={"custom_manager": manager}, pluck="name")
    if batches:
        members.update(
            frappe.get_all("LMS Batch Enrollment", filters={"batch": ["in", batches]}, pluck="member")
        )

    cohorts = frappe.get_all(
        "LMS Plus Cohort", filters={"manager": manager, "is_active": 1}, pluck="name"
    )
    if cohorts:
        members.update(
            frappe.get_all(
                "LMS Plus Cohort Member",
                filters={"parent": ["in", cohorts], "parenttype": "LMS Plus Cohort"},
                pluck="user",
            )
        )

    members.discard(None)
    return members


def get_visible_members() -> set[str] | None:
    """
    Learners whose data the current user may see in aggregate reports.
    Returns None for "no restriction" (LMS admins), a set for Team Managers,
    and throws for everyone else.
    """
    if is_lms_admin():
        return None
    if TEAM_MANAGER_ROLE in frappe.get_roles():
        return get_team_members()
    frappe.throw(_("You are not allowed to view this report."), frappe.PermissionError)


def require_can_view_user(user: str):
    """Allow your own data, LMS admins, and Team Managers for their team."""
    if user == frappe.session.user or is_lms_admin():
        return
    if TEAM_MANAGER_ROLE in frappe.get_roles() and user in get_team_members():
        return
    frappe.throw(_("You are not allowed to view this learner's data."), frappe.PermissionError)
