import frappe


def get_context(context):
    context.faqs = frappe.get_all(
        "LMS Plus FAQ",
        filters={"published": 1},
        fields=["question", "answer", "category"],
        order_by="category asc, order asc",  # Frappe 17 quotes columns itself; backticks are rejected
    )
    context.title = "Frequently Asked Questions"
