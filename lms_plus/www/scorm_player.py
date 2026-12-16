import json
from urllib.parse import quote

import frappe

from lms_plus.api.scorm import get_launch

no_cache = 1


def get_context(context):
    if frappe.session.user == "Guest":
        path = frappe.request.full_path.rstrip("?") if frappe.request else "/lms"
        frappe.local.flags.redirect_location = f"/login?redirect-to={quote(path)}"
        raise frappe.Redirect(302)

    # get_launch checks enrolment / instructor access and prerequisites,
    # and throws PermissionError (rendered as Frappe's 403 page) otherwise.
    launch = get_launch(frappe.form_dict.get("chapter") or "")

    context.launch = launch
    context.launch_json = json.dumps(launch)
    context.csrf_token = frappe.sessions.get_csrf_token()
    context.title = launch["chapter_title"]
    return context
