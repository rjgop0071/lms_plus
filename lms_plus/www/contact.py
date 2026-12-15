import frappe


def get_context(context):
    context.title = "Contact & Support"
    # Contact details are managed by admins in Desk > Contact Us Settings
    # (email_id, phone). Nothing is shown when they are blank.
    settings = frappe.get_cached_doc("Contact Us Settings")
    context.support_email = settings.email_id or ""
    context.support_phone = settings.phone or ""
